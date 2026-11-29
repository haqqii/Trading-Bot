"""Verifikasi TLS harus hidup - terutama di health check.

Health check memanggil `https://api.telegram.org/bot<TOKEN>/...` - token
bot ada di dalam URL. Kalau sertifikatnya tidak dicek, siapa pun di antara
bot dan Telegram bisa membaca token itu dan mengirim pesan seolah-olah dia
bot. `CERT_NONE` dulu dipakai di sini sebagai "perbaikan" kalau sertifikatnya
bermasalah - padahal perbaikannya update CA bundle, bukan mematikan ceknya.
"""
import ast
import os
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Nama yang menandai sertifikat/hostname tidak dicek.

BYPASS_ATTRS = {
    'CERT_NONE': 'mematikan verifikasi sertifikat',
    'PROTOCOL_TLS': 'mematikan verifikasi sertifikat (PROTOCOL_TLS)',
    '_create_unverified_context': 'mematikan verifikasi sertifikat',
    'check_hostname': 'mematikan verifikasi hostname',
}


def _python_files():
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in
                   ('.git', '__pycache__', 'snapshots', 'logs', '.pytest_cache',
                    'node_modules', 'venv', '.venv')]
        for name in files:
            if name.endswith('.py'):
                yield os.path.join(root, name)


def _bypass_in_file(path):
    """Temukan bypass verifikasi TLS di KODE (bukan komentar/teks)."""
    with open(path, encoding='utf-8', errors='replace') as f:
        source = f.read()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    temuan = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in BYPASS_ATTRS:
            temuan.append((node.lineno, node.attr, BYPASS_ATTRS[node.attr]))
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if (kw.arg == 'verify'
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is False):
                    temuan.append((node.lineno, 'verify=False',
                                   'mematikan verifikasi sertifikat (requests)'))
    return temuan


class TestNoTlsBypass:
    def test_tidak_ada_verifikasi_yang_dimatikan(self):
        """Tidak boleh ada kode yang mematikan verifikasi TLS.

        Dicek lewat AST, jadi komentar dan string tidak ikut terhitung -
        dokumentasi soal kenapakei gibi ini dulu dipakai tetap boleh ada.
        """
        temuan = []
        for path in _python_files():
            for lineno, needle, alasan in _bypass_in_file(path):
                temuan.append(
                    f"{os.path.relpath(path, REPO_ROOT)}:{lineno} "
                    f"-> {needle} ({alasan})")
        assert not temuan, (
            "Verifikasi TLS dimatikan di:\n  " + "\n  ".join(temuan))

    def test_health_check_memakai_context_default(self):
        """Health check harus pakai default context (verifikasi hidup)."""
        import scripts.health_check as hc

        with open(hc.__file__, encoding='utf-8') as f:
            source = f.read()
        assert 'ssl.create_default_context()' in source

        temuan = _bypass_in_file(hc.__file__)
        assert not temuan, (
            "health_check.py mematikan verifikasi TLS: "
            + ", ".join(f"{n} (baris {l})" for l, n, _ in temuan))


class TestTlsFailureIsReported:
    """Kalau sertifikatnya memang bermasalah, error-nya harus terlihat -
    bukan diam-diam turun ke koneksi tanpa verifikasi."""

    def test_error_sertifikat_kasih_petunjuk(self, monkeypatch):
        import ssl
        import urllib.request

        import scripts.health_check as hc

        def boom(*args, **kwargs):
            raise ssl.SSLCertVerificationError(
                "certificate verify failed: self signed certificate")

        monkeypatch.setattr(urllib.request, 'urlopen', boom)
        hasil = hc.check_bot_alive('123456:FAKE')

        assert not hasil['ok']
        assert 'sertifikat' in (hasil['error'] or '').lower(), \
            "error harus menyebut masalah sertifikatnya"
        assert 'ca-certificates' in (hasil['error'] or ''), \
            "error harus memberi petunjuk cara memperbaikinya"

    def test_error_biasa_tetap_ditangani(self, monkeypatch):
        import urllib.request

        import scripts.health_check as hc

        def boom(*args, **kwargs):
            raise OSError("koneksi ditolak")

        monkeypatch.setattr(urllib.request, 'urlopen', boom)
        hasil = hc.check_bot_alive('123456:FAKE')
        assert not hasil['ok']
        assert 'koneksi ditolak' in (hasil['error'] or '')
