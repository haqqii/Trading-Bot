"""Konfigurasi CI & deploy - gerbang yang menjaga bot tidak-deploy apa pun.

Yang dijaga di sini:
- deploy.yml menjalankan test SEBELUM deploy (dulu tidak, jadi commit
  yang test-nya gagal tetap bisa dikirim ke produksi)
- test.yml punya batas timeout per test, gerbang coverage, dan cek mypy
- workflow-nya valid YAML
- deploy/deploy.sh tidak punya perintah nyasar (dulu ada "EOF" nyasar
  di akhir file -> exit 127)
"""
import os
import re
import sys

import pytest

yaml = pytest.importorskip("yaml")

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(REPO_ROOT, '.github', 'workflows')


def _load(name):
    path = os.path.join(WORKFLOWS, name)
    with open(path, encoding='utf-8') as f:
        return yaml.safe_load(f)


def _steps(workflow):
    """Semua step dari semua job."""
    out = []
    for job in workflow.get('jobs', {}).values():
        out.extend(job.get('steps', []))
    return out


def _step_names(workflow):
    return [s.get('name') or s.get('uses') or '' for s in _steps(workflow)]


class TestWorkflowsValid:
    @pytest.mark.parametrize("name", ["test.yml", "deploy.yml", "smoke.yml"])
    def test_yaml_valid(self, name):
        workflow = _load(name)
        assert workflow, f"{name} kosong"
        assert 'jobs' in workflow, f"{name} tidak punya jobs"

    def test_semua_step_punya_nama_atau_uses(self):
        for name in ("test.yml", "deploy.yml", "smoke.yml"):
            for step in _steps(_load(name)):
                assert step.get('name') or step.get('uses'), \
                    f"{name}: step tanpa nama dan tanpa uses"


class TestTestWorkflow:
    def test_punya_timeout_per_test(self):
        """Tanpa timeout, satu test macet menggantung CI sampai job timeout."""
        run = " ".join(str(s.get('run', '')) for s in _steps(_load('test.yml')))
        assert '--timeout' in run, \
            "pytest harus jalan dengan --timeout (lihat requirements-test.txt)"

    def test_punya_gerbang_coverage(self):
        run = " ".join(str(s.get('run', '')) for s in _steps(_load('test.yml')))
        assert '--cov-fail-under' in run, \
            "coverage harus punya batas minimum, bukan cuma laporan"

    def test_punya_cek_mypy(self):
        names = " ".join(_step_names(_load('test.yml')))
        assert 'mypy' in names, "CI harus menjalankan mypy"

    def test_matrix_python_termasuk_yang_dipakai_produksi(self):
        """VM produksi jalan Python 3.10 - harus ikut dites."""
        workflow = _load('test.yml')
        job = workflow['jobs']['test']
        versions = job.get('strategy', {}).get('matrix', {}).get(
            'python-version', [])
        if isinstance(versions, str):
            versions = [versions]
        assert '3.10' in [str(v) for v in versions], \
            "Python 3.10 (versi di VM) harus ikut diuji"

    def test_permissions_dibatasi(self):
        workflow = _load('test.yml')
        assert workflow.get('permissions') == {'contents': 'read'}, \
            "token CI tidak perlu lebih dari baca repo"


class TestDeployWorkflow:
    def test_test_jalan_sebelum_deploy(self):
        """Ini inti gerbangnya: commit yang test-nya gagal tidak boleh
        sampai ke produksi."""
        workflow = _load('deploy.yml')
        steps = _steps(workflow)
        idx_test = None
        idx_deploy = None
        for i, step in enumerate(steps):
            run = str(step.get('run', '')) + str(step.get('name', ''))
            if 'pytest' in run and idx_test is None:
                idx_test = i
            # Langkah deploy yang sungguhan: memanggil script lewat ssh
            # dengan mode 'deploy'. (Langkah 'bash -n deploy/ci-deploy.sh'
            # cuma cek sintaks - bukan deploy.)
            if 'bash -s -- deploy' in run and idx_deploy is None:
                idx_deploy = i
        assert idx_test is not None, "deploy.yml tidak menjalankan test"
        assert idx_deploy is not None, "deploy.yml tidak punya langkah deploy"
        assert idx_test < idx_deploy, \
            "test harus jalan SEBELUM langkah deploy"

    def test_punya_cek_mypy(self):
        names = " ".join(_step_names(_load('deploy.yml')))
        assert 'mypy' in names

    def test_health_check_selalu_dijalankan(self):
        workflow = _load('deploy.yml')
        steps = _steps(workflow)
        health = [s for s in steps if 'health' in str(s.get('run', ''))]
        assert health, "deploy.yml harus punya langkah health check"
        for step in health:
            assert 'always()' in str(step.get('if', '')), \
                "health check harus jalan walau deploy gagal"

    def test_sha_divalidasi(self):
        run = " ".join(str(s.get('run', '')) for s in _steps(_load('deploy.yml')))
        assert 'grep -qE' in run and '[0-9a-f]' in run, \
            "SHA yang di-deploy harus divalidasi"

    def test_smoke_test_jalan_sebelum_deploy(self):
        """Smoke test (data live) harus gerbang sebelum deploy.

        Unit test memakai data yang sudah dipotong, jadi config rusak
        (CA bundle usang di server, token salah bentuk, toggle notifikasi
        tidak dihormati) baru ketahuan setelah bot jalan di produksi.
        """
        steps = _steps(_load('deploy.yml'))
        idx_smoke = None
        idx_deploy = None
        for i, step in enumerate(steps):
            run = str(step.get('run', '')) + str(step.get('name', ''))
            if 'smoke_test.py' in run and '--offline' not in run \
                    and idx_smoke is None:
                idx_smoke = i
            if 'bash -s -- deploy' in run and idx_deploy is None:
                idx_deploy = i
        assert idx_smoke is not None, \
            "deploy.yml tidak menjalankan smoke test"
        assert idx_deploy is not None, "deploy.yml tidak punya langkah deploy"
        assert idx_smoke < idx_deploy, \
            "smoke test harus jalan SEBELUM langkah deploy"


class TestSmokeWorkflow:
    """Smoke test harus jalan sendiri, jadi masalah ketahuan tanpa deploy."""

    def test_jalan_setiap_push_ke_master(self):
        workflow = _load('smoke.yml')
        on = workflow.get(True) or workflow.get('on') or {}
        push = on.get('push') or {}
        assert 'master' in (push.get('branches') or []), \
            "smoke test harus jalan di setiap push ke master"

    def test_menjalankan_script_smoke(self):
        run = " ".join(str(s.get('run', '')) for s in _steps(_load('smoke.yml')))
        assert 'scripts/smoke_test.py' in run, \
            "smoke.yml harus menjalankan scripts/smoke_test.py"

    def test_punya_diagnostik_offline(self):
        """Kalau gagal, harus bisa dipisahkan: kode rusak atau provider?"""
        run = " ".join(str(s.get('run', '')) for s in _steps(_load('smoke.yml')))
        assert '--offline' in run, \
            "smoke.yml harus punya langkah diagnostik --offline"

    def test_timeout_ada(self):
        """Smoke test menyentuh jaringan - harus ada batas waktu."""
        workflow = _load('smoke.yml')
        for job in workflow.get('jobs', {}).values():
            assert job.get('timeout-minutes'), \
                "job smoke test harus punya timeout-minutes"


class TestDeployScripts:
    def test_deploy_sh_tidak_ada_perintah_nyasar(self):
        """Dulu ada 'EOF' nyasar di akhir deploy/deploy.sh -> exit 127.

        Dicek dengan sisa baris yang bukan heredoc: setiap baris di luar
        heredoc harus perintah yang wajar.
        """
        path = os.path.join(REPO_ROOT, 'deploy', 'deploy.sh')
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()

        in_heredoc = False
        heredoc_end = None
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if in_heredoc:
                if stripped == heredoc_end:
                    in_heredoc = False
                    heredoc_end = None
                continue
            m = re.search(r"<<-?\s*'?\"?([A-Za-z_][A-Za-z0-9_]*)'?\"?", line)
            if m:
                in_heredoc = True
                heredoc_end = m.group(1)
                continue
            if stripped in ('EOF', 'EOD', 'PY'):
                raise AssertionError(
                    f"deploy/deploy.sh:{i} - '{stripped}' nyasar di luar "
                    "heredoc -> perintah ini gagal saat dijalankan")

    def test_ci_deploy_sh_sintaks_bersih(self):
        import shutil
        import subprocess
        bash = shutil.which('bash')
        if not bash:
            pytest.skip("butuh bash")
        path = os.path.join(REPO_ROOT, 'deploy', 'ci-deploy.sh')
        result = subprocess.run([bash, '-n', path], capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr


class TestRequirements:
    def test_dependency_punya_batas_atas(self):
        """Rilis besar tidak boleh diam-diam masuk ke produksi.

        Perubahan perilaku pandas/yfinance bisa mengubah angka sinyal dan
        hasil backtest - dan hasil itu yang dipakai mengambil keputusan.
        """
        path = os.path.join(REPO_ROOT, 'requirements.txt')
        with open(path, encoding='utf-8') as f:
            lines = [l.strip() for l in f if l.strip()
                     and not l.strip().startswith('#')]
        assert lines, "requirements.txt kosong"
        for line in lines:
            assert '>=' in line, f"{line}: harus punya batas bawah"
            assert '<=' in line or '<' in line, \
                f"{line}: harus punya batas atas (versi mayor)"

    def test_dependencies_yang_dipakai_terdaftar(self):
        """Semua dependency yang di-import harus ada di requirements.txt."""
        path = os.path.join(REPO_ROOT, 'requirements.txt')
        with open(path, encoding='utf-8') as f:
            content = f.read().lower()
        for package in ('python-telegram-bot', 'yfinance', 'pandas', 'numpy',
                        'requests', 'matplotlib', 'pillow', 'psutil'):
            assert package in content, \
                f"{package} dipakai di kode tapi tidak ada di requirements.txt"

    def test_requirements_test_memakai_timeout(self):
        path = os.path.join(REPO_ROOT, 'requirements-test.txt')
        with open(path, encoding='utf-8') as f:
            content = f.read().lower()
        assert 'pytest-timeout' in content, \
            "pytest-timeout dipakai di CI tapi tidak ada di requirements-test.txt"

    def test_requirements_test_memakai_stub_requests(self):
        """Stub types requests harus ada, supaya mypy sama di mana saja.

        Tanpa stub, mypy hanya bisa cek kode yang menyentuh requests kalau
        requests yang terpasang punya py.typed. Di laptop dev versinya bisa
        lebih lama dan tidak punya anotasi - sehingga error yang sama lolos
        lokal tapi merah di CI (persis yang terjadi di mypy: 4 error
        arg-type di news/stock/crypto service).
        """
        path = os.path.join(REPO_ROOT, 'requirements-test.txt')
        with open(path, encoding='utf-8') as f:
            content = f.read().lower()
        assert 'types-requests' in content, \
            "types-requests harus ada di requirements-test.txt supaya " \
            "pemeriksaan tipe requests tidak bergantung versi requests"
