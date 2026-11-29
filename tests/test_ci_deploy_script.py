"""Test deploy/ci-deploy.sh: deploy commit, health check, dan rollback otomatis."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_SCRIPT = REPO_ROOT / "deploy" / "ci-deploy.sh"

def _find_bash():
    """Cari bash yang benar-benar bisa jalan.

    Di Windows, 'bash' di PATH sering berarti bash.exe dari WSL, yang
    tidak punya /bin/bash di dalam distro - memanggilnya gagal dengan
    "CreateProcessCommon: execvpe(/bin/bash) failed". Bash Git (MSYS)
    juga biasa ada, jadi keduanya dicoba.
    """
    candidates = []
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    # Git Bash di Windows tidak selalu ada di PATH
    for extra in (r"C:\Program Files\Git\bin\bash.exe",
                  r"C:\Program Files\Git\usr\bin\bash.exe"):
        if os.path.exists(extra):
            candidates.append(extra)
    for candidate in candidates:
        try:
            probe = subprocess.run([candidate, "-c", "echo ok"],
                                   capture_output=True, timeout=15)
        except Exception:
            continue
        if probe.returncode == 0 and b"ok" in probe.stdout:
            return candidate
    return None


BASH = _find_bash()

pytestmark = pytest.mark.skipif(
    BASH is None or shutil.which("git") is None,
    reason="butuh bash yang jalan (bukan WSL) + git",
)


def _git(cwd, *args):
    result = subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def vm(tmp_path):
    """Palsukan VM: repo git + stub systemctl/sudo + interpreter palsu."""
    origin = tmp_path / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "master", str(origin)], check=True
    )

    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "master")
    shas = []
    for name in ("v1.txt", "v2.txt"):
        (work / name).write_text(name)
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", name)
        shas.append(_git(work, "rev-parse", "HEAD"))
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "master")

    bot = tmp_path / "bot"
    subprocess.run(["git", "clone", "-q", str(origin), str(bot)], check=True)
    _git(bot, "reset", "--hard", shas[0])  # bot jalan di commit v1
    (bot / "requirements.txt").write_text("")
    (bot / ".env").write_text("TELEGRAM_BOT_TOKEN=test\n")
    (bot / "data").mkdir()
    (bot / "scripts").mkdir()
    stub = bot / "stub"
    stub.mkdir()

    (stub / "unit").write_text("[Service]\nExecStart=stub/fakepy main.py\n")
    (stub / "fakepy").write_text(
        '#!/bin/sh\ncase "$1" in\n  -m) exit 0 ;;\n  *) exit "${HEALTH_RC:-0}" ;;\nesac\n'
    )
    (stub / "fakepy").chmod(0o755)
    (stub / "wrapper.sh").write_text(
        "#!/bin/sh\n"
        "systemctl() {\n"
        # Catat semua pemanggilan systemctl - supaya nama service yang
        # dipakai script deploy bisa diuji (nama yang salah harus
        # ketahuan, bukan lolos diam-diam).
        "  echo \"systemctl $*\" >> stub/systemctl.log\n"
        "  case \"$1\" in\n"
        "    cat) cat stub/unit ;;\n"
        "    is-active) return \"${ACTIVE_RC:-0}\" ;;\n"
        "    restart) echo restart >> stub/restart.log ;;\n"
        "    *) return 0 ;;\n"
        "  esac\n"
        "}\n"
        "sudo() { if [ \"$1\" = \"-n\" ]; then shift; fi; \"$@\"; }\n"
        '. "' + DEPLOY_SCRIPT.as_posix() + '" "$@"\n'
    )

    return {"bot": bot, "sha_v1": shas[0], "sha_v2": shas[1]}


def _run(vm, *args, health_rc=0, active_rc=0):
    env = os.environ.copy()
    env.update({
        "BOT_DIR": ".",
        "HEALTH_TIMEOUT": "1",
        "HEALTH_INTERVAL": "1",
        "HEALTH_RC": str(health_rc),
        "ACTIVE_RC": str(active_rc),
    })
    return subprocess.run(
        [BASH, "stub/wrapper.sh", *args],
        cwd=vm["bot"], env=env, capture_output=True, text=True,
    )


def _head(vm):
    return _git(vm["bot"], "rev-parse", "HEAD")


def _restarts(vm):
    log = vm["bot"] / "stub" / "restart.log"
    return len(log.read_text().splitlines()) if log.exists() else 0


def _systemctl_calls(vm):
    log = vm["bot"] / "stub" / "systemctl.log"
    return log.read_text().splitlines() if log.exists() else []


def test_preflight_lapor_konfigurasi(vm):
    """Preflight harus menampilkan apa yang akan dipakai, tanpa mengubah
    apa pun."""
    # VM palsu harus punya berkas bot, kalau tidak preflight (benar)
    # melaporkan main.py hilang.
    (vm["bot"] / "main.py").write_text("print('bot')\n")
    (vm["bot"] / "requirements.txt").write_text("requests\n")

    result = _run(vm, "preflight")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Preflight OK" in result.stdout, result.stdout
    assert "main.py   : ada" in result.stdout, result.stdout
    assert "Remote origin : ada" in result.stdout, result.stdout
    # Preflight tidak boleh menyentuh service.
    assert _restarts(vm) == 0


def test_preflight_melapor_kalau_bot_tidak_ada(vm):
    """Kalau main.py hilang, preflight harus gagal dengan pesan jelas."""
    result = _run(vm, "preflight")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "main.py tidak ada" in result.stdout, result.stdout


class TestAutoDetect:
    """Path bot & nama service harus terdeteksi sendiri.

    Konvensi di server berbeda-beda:
      - deploy.sh (setup manual)  -> /home/ubuntu/Trading-Bot, service 'ochobot'
      - deploy/bot-saham.service  -> /home/ubuntu/bot-saham, service 'bot-saham'
    Script deploy tidak boleh menebak - kalau salah, dia akan cd ke folder
    yang kosong atau restart service yang tidak ada.
    """

    @staticmethod
    def _vm_lain(vm, service, working_dir):
        """Buat unit palsu dengan nama service & WorkingDirectory tertentu."""
        stub = vm["bot"] / "stub"
        (stub / "unit").write_text(
            f"[Service]\nWorkingDirectory={working_dir}\n"
            "ExecStart=stub/fakepy main.py\n")
        # stub systemctl harus membalas 'cat' dengan unit yang benar dan
        # menolak service lain.
        (stub / "wrapper.sh").write_text(
            "#!/bin/sh\n"
            "systemctl() {\n"
            "  echo \"systemctl $*\" >> stub/systemctl.log\n"
            "  case \"$1\" in\n"
            f"    cat) if [ \"$2\" = '{service}' ]; then cat stub/unit; fi ;;\n"
            "    is-active) return \"${ACTIVE_RC:-0}\" ;;\n"
            "    restart) echo restart >> stub/restart.log ;;\n"
            "    *) return 0 ;;\n"
            "  esac\n"
            "}\n"
            "sudo() { if [ \"$1\" = '-n' ]; then shift; fi; \"$@\"; }\n"
            '. "' + DEPLOY_SCRIPT.as_posix() + '" "$@"\n'
        )
        return vm

    def test_service_terdeteksi_dari_unit(self, vm):
        """Service 'ochobot' harus dipakai kalau itu yang ada."""
        vm = self._vm_lain(vm, "ochobot", ".")
        env = os.environ.copy()
        env.update({
            "BOT_DIR": ".", "HEALTH_TIMEOUT": "1", "HEALTH_INTERVAL": "1",
            "HEALTH_RC": "0", "ACTIVE_RC": "0",
        })
        # BOT_DIR dipaksa supaya tes ini fokus ke deteksi SERVICE.
        hasil = subprocess.run(
            [BASH, "stub/wrapper.sh", "deploy", vm["sha_v2"]],
            cwd=vm["bot"], env=env, capture_output=True, text=True)
        assert hasil.returncode == 0, hasil.stdout + hasil.stderr
        assert "Servis: ochobot" in hasil.stdout, hasil.stdout

    def test_galat_jelas_kalau_bot_tidak_ada(self, vm):
        """Kalau bot tidak ketemu, pesannya harus jelas - bukan 'No such
        file' yang tidakhelpful."""
        stub = vm["bot"] / "stub"
        (stub / "wrapper.sh").write_text(
            "#!/bin/sh\n"
            "systemctl() { return 1; }\n"
            "sudo() { if [ \"$1\" = '-n' ]; then shift; fi; \"$@\"; }\n"
            '. "' + DEPLOY_SCRIPT.as_posix() + '" "$@"\n'
        )
        env = os.environ.copy()
        env.pop("BOT_DIR", None)
        env.update({"HEALTH_TIMEOUT": "1", "HEALTH_INTERVAL": "1",
                    "HEALTH_RC": "0", "ACTIVE_RC": "0"})
        hasil = subprocess.run(
            [BASH, "stub/wrapper.sh", "deploy", vm["sha_v2"]],
            cwd=vm["bot"], env=env, capture_output=True, text=True)
        assert hasil.returncode == 1, hasil.stdout + hasil.stderr
        assert "tidak ada unit systemd bot" in hasil.stdout, hasil.stdout
        assert "SERVICE=" in hasil.stdout, \
            "pesan harus menjelaskan cara memaksa nama service"


def test_deploy_installs_target_commit_and_restarts(vm):
    result = _run(vm, "deploy", vm["sha_v2"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(vm) == vm["sha_v2"]
    assert _restarts(vm) == 1


def test_health_ok_keeps_new_commit(vm):
    _run(vm, "deploy", vm["sha_v2"])
    result = _run(vm, "health", health_rc=0)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _head(vm) == vm["sha_v2"]
    assert _restarts(vm) == 1  # tidak ada restart tambahan


def test_health_fail_rolls_back_to_previous_commit(vm):
    _run(vm, "deploy", vm["sha_v2"])
    result = _run(vm, "health", health_rc=1)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _head(vm) == vm["sha_v1"]
    assert _restarts(vm) == 2  # restart deploy + restart rollback


def test_service_name_yang_dipakai_benar(vm):
    """Script deploy harus me-restart service yang benar.

    Stub systemctl menerima semua nama service, jadi kalau script-nya
    salah nama, tanpa test ini error-nya lolos diam-diam.
    """
    _run(vm, "deploy", vm["sha_v2"])
    calls = _systemctl_calls(vm)
    restarts = [c for c in calls if c.startswith("systemctl restart")]
    assert restarts, "deploy harus me-restart service"
    assert all(c.split()[-1] == "bot-saham" for c in restarts), (
        f"restart ke service yang salah: {restarts}")


def test_service_not_active_triggers_rollback(vm):
    _run(vm, "deploy", vm["sha_v2"])
    result = _run(vm, "health", health_rc=0, active_rc=3)
    assert result.returncode == 1, result.stdout + result.stderr
    assert _head(vm) == vm["sha_v1"]
