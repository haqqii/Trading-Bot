"""Dokumentasi harus sesuai dengan command yang benar-benar ada.

Dulu README mendokumentasikan 4 command yang tidak pernah ada
(/alertbuy, /alertsell, /alerts, /alertdel) dan SPEC mendokumentasikan
/signal + /watchlist yang juga tidak ada. User yang mengikuti
dokumentasi itu dapat "unknown command".

Test ini memindai README dan SPEC, lalu membandingkan tiap command yang
disebut dengan command yang benar-benar didaftarkan di bot.
"""
import os
import re
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _registered_commands():
    """Semua nama command yang didaftarkan di bot."""
    src = open(os.path.join(REPO_ROOT, 'handlers', 'command_handlers.py'),
               encoding='utf-8').read()
    cmds = set()
    for m in re.finditer(r'CommandHandler\(\s*\[([^\]]*)\]', src):
        cmds.update(re.findall(r'"([a-z_]+)"', m.group(1)))
    for m in re.finditer(r'CommandHandler\(\s*"([a-z_]+)"', src):
        cmds.add(m.group(1))
    return cmds


# Nama command yang disebut di dokumentasi tapi BUKON command bot ini:
# perintah milik pihak lain (BotFather, CoinGecko) atau potongan nama.
BUKAN_COMMAND_BOT = {
    'newbot',      # perintah BotFather untuk bikin token
    'search',      # endpoint /search CoinGecko
    'alert',       # "/alert*" = penjelas, bukan command
    'bin',         # "bin" dari "/binance"? - bukan command bot
    'home',        # "/home/ubuntu/..." = path di server, bukan command
    'opt',         # "/opt/..." = path di server, bukan command
}


def _documented_commands(path):
    """Command yang disebut di file dokumentasi."""
    text = open(path, encoding='utf-8').read()
    found = set()
    # dalam backtick: `/xxx`
    for m in re.finditer(r'`/([a-z_]+)', text):
        found.add(m.group(1))
    # "| `/xxx` |" di tabel
    for m in re.finditer(r'^\|\s*`/([a-z_]+)`', text, re.M):
        found.add(m.group(1))
    # "| `/xxx` or `/yyy` |"
    for m in re.finditer(r'`/([a-z_]+)`\s+or\s+`/([a-z_]+)`', text):
        found.add(m.group(1))
        found.add(m.group(2))
    # "- `/xxx` -" di daftar bullet
    for m in re.finditer(r'^- `/([a-z_]+)', text, re.M):
        found.add(m.group(1))
    return found - BUKAN_COMMAND_BOT


class TestDocsMatchRegisteredCommands:
    @pytest.mark.parametrize("doc", ["README.md", os.path.join('docs', 'SPEC.md')])
    def test_command_terdokumentasi_terdaftar(self, doc):
        path = os.path.join(REPO_ROOT, doc)
        terdaftar = _registered_commands()
        palsu = sorted(_documented_commands(path) - terdaftar)
        assert not palsu, (
            f"{doc} mendokumentasikan command yang tidak ada di bot: "
            f"{palsu}. User akan dapat 'unknown command'.")

    def test_ada_command_yang_terdaftar_dan_didokumentasikan(self):
        """Command inti harus terdokumentasikan (kalau tidak, user tidak
        tahu command-nya ada)."""
        terdaftar = _registered_commands()
        inti = {'start', 'harga', 'sinyal', 'favorit', 'add', 'remove',
                'analisa', 'crypto', 'bsjp', 'tf', 'notifikasi', 'portfolio',
                'buy', 'sell', 'chart', 'stats', 'health', 'help'}
        didokumentasikan = (_documented_commands(os.path.join(REPO_ROOT, 'README.md'))
                          | _documented_commands(os.path.join(REPO_ROOT, 'docs',
                                                           'SPEC.md')))
        hilang = sorted(i for i in inti if i not in didokumentasikan)
        assert not hilang, f"command ini tidak ada di dokumentasi: {hilang}"


class TestReadmeExamples:
    """Contoh di README harus bisa dipakai."""

    def test_contoh_add_pakai_harga_angka(self):
        """`/add BBCA BREN` gagal - harga harus angka."""
        text = open(os.path.join(REPO_ROOT, 'README.md'),
                    encoding='utf-8').read()
        for m in re.finditer(r'^/add\s+(\S+)\s+(\S+)\s+→', text, re.M):
            target = m.group(2)
            assert target.replace('.', '', 1).replace('-', '', 1).isdigit(), (
                f"contoh `/add {m.group(1)} {target}` - harga harus angka "
                "(bot akan menolak dengan 'Harga harus angka!')")

    def test_contoh_tf_pakai_interval_valid(self):
        """`/tf 15` tidak dikenal - yang valid '15m'."""
        from config.settings import INTERVAL_TO_KEY
        text = open(os.path.join(REPO_ROOT, 'README.md'),
                    encoding='utf-8').read()
        for m in re.finditer(r'^/tf\s+(\S+)\s+→', text, re.M):
            raw = m.group(1).lower()
            assert raw in INTERVAL_TO_KEY, (
                f"contoh `/tf {raw}` tidak dikenal. "
                f"Valid: {', '.join(sorted(INTERVAL_TO_KEY))}")
