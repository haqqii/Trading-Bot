# Bot Sinyal Saham Indonesia - Specification

## 1. Project Overview

**Nama Proyek:** IDX Stock Signal Bot (Bot Sinyal Saham Indonesia)
**Tipe:** Telegram Bot
**Fitur Utama:** Memberikan sinyal beli/jual untuk saham-saham Indonesia berdasarkan analisis teknikal sederhana
**Target User:** Trader saham Indonesia yang ingin mendapatkan sinyal trading otomatis

## 2. UI/UX Specification

### Layout Pesan
- Format pesan menggunakan Markdown untuk keterbacaan
- Setiap sinyal mencakup: nama saham, harga, arah sinyal (BUY/SELL), level entry, take profit, stop loss

### Komponen UI
1. **Main Menu** - Tombol keyboard inline untuk navigasi
2. **Sinyal Card** - Format menampilkan sinyal dengan warna/warning emoji
3. **Price List** - Daftar harga saham pilihan
4. **Settings** - Pengaturan notifikasi

### Visual Style
- Emoji untuk indikasi: 📈 (naik/BUY), 📉 (turun/SELL), ⚠️ (peringatan)
- Format code untuk harga dan angka
- Pembatas antar section

## 3. Functionality Specification

### Core Features

#### 3.1 Sinyal Trading Otomatis
- Analisis teknikal untuk saham IDX dan crypto (CoinGecko + Yahoo)
- Indikator: RSI (Wilder), MA crossover, MACD, Bollinger Bands, VWAP,
  ADX, Stochastic, Ichimoku, Support/Resistance (pivot + fibonacci +
  volume profile)
- Scoring multi-indikator berbobot; sinyal BUY/SELL/REVERSAL dengan
  kualitas WEAK/MODERATE/STRONG
- Mesin v2 (akurasi):
  - Indikator yang hilang di-skip dari scoring dan menurunkan kualitas
    sinyal (data fallback yang tidak lengkap tidak bisa jadi STRONG)
  - Konfirmasi trend besar (HTF): sinyal melawan arah besar kehilangan
    poin ke sisi lawan
  - TP/SL sadar S/R: TP diklem di depan resistance, SL dipindah ke
    balik support/resistance yang masuk akal (0.5-3x ATR)
    - Level S/R gabungan: pivot point + Fibonacci + **volume profile**
      (HVN = harga yang ramai diperdagangkan). Volume profile menghitung
      volume per level harga dari 50 bar terakhir, lalu HVN-nya dipakai
      sebagai support/resistance
    - Catatan: rentang harga dan volume harus dari bar yang SAMA. Dulu
      rentangnya dari 50 bar terakhir tapi volumenya dari 50 bar
      terlama, jadi indeks binnya negatif - untuk aset tren naik hasilnya
      error (semua zona VP dibuang diam-diam), untuk indeks negatif kecil
      numpy membungkusnya diam-diam (volume masuk bin yang salah)
  - ATR live dan ATR backtest pakai rumus yang sama (true range):
    `calculate_atr` di `utils/indicators.py` dipakai harness backtest DAN
    bot live (jalur Yahoo). Jalur CoinGecko tidak punya high/low (cuma
    sparkline per jam), jadi ATR-nya diestimasi per jam lalu diskalakan ke
    timeframe dengan akar waktu (`scale_atr_to_interval`)
  - Gate volatilitas ekstrem (ATR% > 6% saham / 10% crypto) menurunkan
    kualitas sinyal
- Regime gate (ADX): aturan yang dipakai menyesuaikan kondisi pasar  - ADX > 25 (tren): MA/MACD penuh, BB dikurangi, RSI ekstrem yang
    berlawanan arah dengan tren (mis. RSI 25 saat harga turun) dikurangi
  - ADX < 20 (sideways): MA/MACD dikurangi (saling berbalik = noise),
    BB diperkuat (sentuh band = mean reversion)
  - Tanpa ADX (data fallback) skor dihitung seperti biasa
  - Sudah diukur (lihat 3.1.1): tidak membaik, jadi default-nya MATI.
    Nyalakan lagi: `FEATURES['regime_gate'] = True` di
    `services/signal_service.py`
- Gerbang tren harian (crypto): satu-satunya aturan yang expectancy-nya
  positif (lihat 3.1.1)
  - Timeframe 1440 (harian): sinyal SELL hanya diambil kalau tren harian
    sedang naik (MA50 > MA100, deadband 0,15%); sinyal BUY/REVERSAL tidak
    diambil - hasil ukurnya negatif di semua jendela
  - Tren yang tidak diketahui (data bukan dari Yahoo, atau bar-nya kurang
    dari 100) memblokir sinyal, bukan melepaskannya
  - Timeframe intraday TIDAK digerbang: belum diukur dan hasil ukurnya
    negatif
  - Satu sumber aturan: `utils/strategy.py`, dipakai bot live dan harness
    backtest - jadi angka di 3.1.1 bisa direproduksi persis
  - Data harian yang dipakai scan sekarang 1 tahun (bukan 3 bulan):
    MA100 butuh lebih dari 100 bar, 3 bulan hanya ~90 bar dan trennya
    selalu 'flat' (= tidak diketahui)
- Aturan keluar (exit management) - SL bergerak, bukan diam:
  - TP1 kena -> SL digeser ke harga entry (breakeven)
  - TP2 kena -> SL trailing (1.5x ATR dari harga, minimal di level TP1)
  - Trailing bisa dimatikan lewat `FEATURES['exit_trailing']` (default
    menyala = perilaku sekarang): SL tetap terkunci di entry, tapi tidak
    pernah mengikuti harga - winner yang masih jalan tidak dipotong.
    Hasil ukurnya di 3.1.1
  - SL yang sudah digeser tidak pernah turun lagi, jadi profit terkunci
    tidak hilang saat harga berbalik
  - SL yang sudah digeser langsung ditulis ke DB, jadi restart tidak
    membuat SL dihitung ulang (lalu turun lagi)
  - Exit dicatat dengan jenisnya: `sl` (cut loss), `beakeven` (SL di
    entry), `trailing` (SL bergerak). Exit beakeven/trailing hanya
    dihitung sebagai win kalau benar-benar menutup di sisi profit -
    harga bisa meloncat melewati level SL
  - Harga exit = harga pasar saat posisi ditutup (bukan level SL), dan
    P/L realisasinya ditampilkan di pesan
- Win rate diukur dengan backtest walk-forward (`scripts/backtest.py`),
  termasuk mode A/B klasik vs v2, A/B regime gate, dan A/B aturan keluar
  - `--compare features` (klasik vs v2), `--compare regime` (ADX on/off),
    `--compare exit` (SL diam vs SL bergerak)
  - Model exit: `tp1` (keluar di TP1), `signal` (tahan 100% sampai TP3/SL -
    inilah yang bot live lakukan, jadi ini model yang paling sesuai untuk
    menilai bot), `ladder` (partial profit 1/3 di TP1, 1/3 di TP2 - bot
    TIDAK pernah menyuruh partial close, jadi model ini hanya perbandingan)
  - Expectancy juga dihitung dalam R (1R = jarak entry ke SL awal)
  - Asumsi harness (harus sama dengan bot live, kalau tidak hasil ukur
    tidak berlaku untuk produksi):
    - **Satu posisi terbuka per aset.** Bot live cuma membuka satu posisi
      per ticker; sinyal baru untuk aset yang sama menggantikan posisi
      yang lama. Dulu harness cuma pakai cooldown (12 bar) sementara
      horizon 40 bar, jadi sampai 4 posisi tumpang tindih untuk satu
      ticker - semuanya mengikuti harga yang sama. Expectancy per trade
      jadi overweight (trade-nya saling berkorelasi sempurna) dan total
      PnL bukan kurva ekuitas. Perilaku lama masih bisa diukur dengan
      `--allow-overlapping`.
    - **Isi di OPEN bar setelah bar sinyal.** Sinyal dihitung dari data
      bar i, jadi close bar i baru diketahui setelah bar itu selesai;
      user menerima notifikasi setelah itu dan mengisi di bar berikutnya.
      Isi di close bar i adalah asumsi yang tak mungkin terjadi dan
      optimistic. Jarak TP/SL (dihitung dari ATR) tetap sama, hanya
      dipindah mengikuti harga isi sebenarnya. Perilaku lama masih bisa
      diukur dengan `--fill close`.
    - Sinyal yang DITOLAK (digerbang keluar, atau diblokir karena
      posisinya masih hidup) tidak boleh menelan slot cooldown - cooldown
      dihitung dari sinyal terakhir yang benar-benar diambil
    - Cooldown harness dihitung per arah ("bar minimum antara dua sinyal
      searah"). Aturan 24 jam di bot live lain hal: itu cooldown level
      notifikasi (mencegah rekomendasi berulang untuk aset yang sama),
      bukan aturan strategi. Aturan posisi satu-per-aset di atas yang
      meniru perilaku bot
    - SL dicek sebelum TP di bar yang sama (pesimis)
    - Exit SL diisi di harga close kalau bar ditutup di sisi buruk dari
      stop, di level stop kalau bar ditutup di sisi baik - bot live
      menutup di harga yang terlihat saat polling
    - Win/loss ditentukan dari hasil P/L, bukan dari jenis exit, supaya
      dua lengan A/B bisa dibandingkan
    - Trailing di-backtest diikat ke ekstrem bar, bot live mengikatnya
      ke harga polling terakhir
  - Contoh ukur aturan keluar (saham IDX):
    `python scripts/backtest.py --market stock --tickers BBCA.JK,BBRI.JK,TLKM.JK --interval 1h --period 6mo --compare exit --exit-model signal`
  - Contoh ukur regime gate (crypto):
    `python scripts/backtest.py --market crypto --tickers BTC-USD,ETH-USD --interval 1h --period 90d --compare regime`
  - Cara menjalankan tiap fitur bisa dimatikan lewat flag `FEATURES` di
    `services/signal_service.py` (`regime_gate`, `exit_mgmt`,
    `exit_trailing`), jadi A/B bisa dilakukan tanpa mengubah kode lain

#### 3.1.1 Hasil ukur (30 Oktober 2026, aturan keluar diukur ulang 29 November 2026)

Semua angka dari `scripts/backtest.py`, fee 0,30%/putaran untuk saham IDX
dan 0,16% untuk crypto. Expectancy = rata-rata P/L per trade.

Aturan keluar (model exit 'signal' - tahan 100% sampai TP3/SL, sama dengan
bot live; diukur ulang 29 November 2026, setelah volume profile DAN harness
diperbaiki). Tiga lengan: SL diam / SL bergerak (breakeven + trailing) /
breakeven-saja (SL terkunci di entry, tanpa trailing):

| Crypto (BTC/ETH/SOL/ADA/DOGE, 1h) | Metrik | SL diam | SL bergerak | Breakeven-saja |
|---|---|---|---|---|
| 2026-03-03 s/d 2026-06-01 | expectancy | -0,461 %/trade | -0,240 %/trade | -0,349 %/trade |
| | kurva ekuitas | -90,1% | **-76,5%** | -85,8% |
| | win rate (diputuskan) | 14% | 23% | 11% |
| | timeout | 27% | 14% | 17% |
| | jumlah trade | 476 | 559 | 527 |
| 2026-06-01 s/d 2026-09-01 | expectancy | -0,088 %/trade | -0,293 %/trade | -0,121 %/trade |
| | kurva ekuitas | **-43,8%** | -83,3% | -55,2% |
| | win rate (diputuskan) | 17% | 20% | 13% |
| | timeout | 35% | 15% | 21% |
| | jumlah trade | 443 | 550 | 506 |
| 2026-09-01 s/d 2026-11-30 | expectancy | -0,477 %/trade | -0,427 %/trade | -0,293 %/trade |
| | kurva ekuitas | -90,5% | -92,6% | **-80,1%** |
| | win rate (diputuskan) | 16% | 23% | 12% |
| | timeout | 30% | 14% | 22% |
| | jumlah trade | 452 | 564 | 490 |
| **gabungan semua jendela** | expectancy | -0,346 %/trade | -0,320 %/trade | -0,256 %/trade |
| | kurva ekuitas | -99,5% | -99,7% | **-98,7%** |
| | win rate (diputuskan) | 16% | 22% | 12% |
| | timeout | 31% | 14% | 20% |
| | jumlah trade | 1371 | 1673 | 1523 |

| Saham IDX (BBCA/BBRI/TLKM, 1h) | Metrik | SL diam | SL bergerak | Breakeven-saja |
|---|---|---|---|---|
| 2025-06-01 s/d 2025-12-01 | expectancy | 0,088 %/trade | -0,340 %/trade | -0,308 %/trade |
| | kurva ekuitas | **3,9%** | -39,3% | -32,4% |
| | win rate (diputuskan) | 23% | 27% | 14% |
| | timeout | 34% | 6% | 17% |
| | jumlah trade | 91 | 132 | 113 |
| 2025-12-01 s/d 2026-06-01 | expectancy | -0,455 %/trade | -0,340 %/trade | -0,767 %/trade |
| | kurva ekuitas | -41,1% | **-37,7%** | -61,6% |
| | win rate (diputuskan) | 16% | 25% | 10% |
| | timeout | 21% | 8% | 14% |
| | jumlah trade | 104 | 123 | 118 |
| 2026-06-01 s/d 2026-11-30 | expectancy | -1,241 %/trade | -1,017 %/trade | -0,937 %/trade |
| | kurva ekuitas | -78,6% | -79,9% | **-72,2%** |
| | win rate (diputuskan) | 12% | 18% | 11% |
| | timeout | 20% | 5% | 12% |
| | jumlah trade | 118 | 149 | 128 |
| **gabungan semua jendela** | expectancy | -0,593 %/trade | -0,590 %/trade | -0,683 %/trade |
| | kurva ekuitas | **-86,9%** | -92,4% | -92,8% |
| | win rate (diputuskan) | 16% | 23% | 11% |
| | timeout | 25% | 6% | 14% |
| | jumlah trade | 313 | 404 | 359 |

Yang berubah jelas: posisi yang sudah kena TP1 tidak lagi menggantung
sampai akhir horizon, dan lebih banyak trade selesai di sisi profit
(win rate naik, timeout turun drastis). Tapi **expectancy per trade dan
hasil kumulatifnya bisa berlawanan arah**, karena SL bergerak menutup
posisi lebih cepat sehingga lebih banyak sinyal sempat diambil.

Hasilnya **tidak sama di tiap jendela** - SL diam menang di 2 dari
3 jendela crypto dan 2 dari 3 jendela saham, dan lengan breakeven-saja
menang di 1 dari 3 jendela per pasar. Jadi fitur
ini tidak menang seragam: dia mengurangi risiko per trade (posisi yang
sudah profit tidak balik jadi loss penuh) tapi menambah frekuensi trade.

**Cara mengulang** (ticker sama, periode berbeda):

```
python scripts/ukur_aturan_keluar.py --market crypto --varian tiga \
  --tickers BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD \
  --windows "2026-03-03:2026-06-01,2026-06-01:2026-09-01,2026-09-01:2026-11-30"

python scripts/ukur_aturan_keluar.py --market stock --varian tiga \
  --tickers BBCA.JK,BBRI.JK,TLKM.JK \
  --windows "2025-06-01:2025-12-01,2025-12-01:2026-06-01,2026-06-01:2026-11-30"
```

**FEATURES['exit_mgmt'] tetap menyala (default).** Alasannya dua, dan
bedanya penting:

- **Efek ke return tidak stabil.** SL diam menang 4 dari 6 jendela (2 dari
  3 per pasar). Di dua jendela tempat SL bergerak menang, selisihnya
  justru besar (+13,6% crypto, +3,4% saham). Secara gabungan hampir seri
  di crypto (-0,2%) dan SL diam lebih baik di saham (-5,5%). Artinya
  selisihnya noise, bukan tren.
- **Penurunan risiko konsisten di semua jendela.** Timeout turun dari 31%
  ke 14% (crypto) dan 25% ke 6% (saham); win rate naik ~7 poin. Ini
  berlaku di keenam jendela tanpa kecuali.

Jadi: return-nya noise, risiko-nya jelas turun. Fitur yang mengurangi
risiko dengan biaya return yang tidak jelas lebih layak dibiarkan
menyala daripada dimatikan berdasarkan satu jendela.

**Mekanismenya sekarang jelas.** Di jendela saham Jun-Nov 2025 (pasar
naik - expectancy SL diam +0,088 %/trade), SL bergerak mengubah
kurva ekuitas dari **+3,9%** jadi **-39,3%**: trailing stop setelah TP2
memotong winner yang tadinya bisa jalan jauh. Kalau nanti defaultnya
mau diubah, kandidat yang lebih masuk akal bukan mematikan SL bergerak,
tapi **tidak memakai trailing** (cuma breakeven setelah TP1) - itu
tetap mengunci profit tanpa memotong winner. (Sudah diuji - hasilnya di
bagian "Opsi trailing stop" di bawah: ternyata kandidat itu tidak menang
seragam, dan penyebab kerusakan di pasar naik ternyata bukan hanya
trailing.)

**Opsi trailing stop (`FEATURES['exit_trailing']`) - sudah diukur 29 November
2026, default tidak diubah.** Kode punya satu flag tambahan: kalau
dimatikan, trailing stop setelah TP2 tidak dipakai - SL tetap terkunci di
harga entry (profit aman) tapi tidak pernah mengikuti harga. Default-nya
`True` (= perilaku sekarang).

Tiga lengan diukur di jendela yang sama (model exit 'signal', fee 0,30%
saham / 0,16% crypto, horizon 40, cooldown 12) - angkanya ada di tabel
"aturan keluar" di atas.

**Dugasan "trailing yang memotong winner" tidak terbukti.** Breakeven-saja
tidak menang di semua jendela: dia menang **tepat 1 dari 3 jendela per
pasar**. Saham: Jun-Nov 2025 SL diam, Des-Jun 2026 SL bergerak, Jun-Nov
2026 breakeven-saja. Crypto: Mar-Jun 2026 SL bergerak, Jun-Sep 2026 SL
diam, Sep-Nov 2026 breakeven-saja. Di gabungan saham breakeven-saja justru
yang **terburuk** (-92,8%); di gabungan crypto hanya unggul tipis
(-98,7% vs -99,5% / -99,7%) - beda <1 poin di kurva yang sudah -99%, jadi
itu noise.

Yang jelas berubah: **win rate turun** (16% → 12% crypto, 16% → 11% saham).
Breakeven menutup banyak posisi di ~0% (minus fee), jadi tercatat sebagai
loss, dan banyak jalan ke TP3 yang bisa terjadi tidak terjadi.

**Temuan yang lebih penting dari dugaan awal.** Di jendela saham
Jun-Nov 2025 (pasar naik, SL diam +3,9%), breakeven-saja tetap **-32,4%**.
Artinya penyebab kerusakan di pasar naik **bukan hanya trailing** - sekadar
memindahkan SL ke entry saja sudah cukup merusak, karena posisi yang tadinya
bisa jalan ke TP3 ditutup lebih dulu di ~0%. Trailing cuma memperburuk di
beberapa kasus, bukan penyebab utamanya.

**Default tidak diubah.** `FEATURES['exit_trailing']` tetap `True`.
Alasannya: ketiga lengan bergantian menang per jendela (tidak ada yang
dominan), dan breakeven-saja tidak memberi penurunan risiko yang konsisten -
timeout-nya di antara dua lengan lain, sementara win rate-nya justru paling
rendah. Opsi ini tetap ada di kode dan terukur, jadi bisa diulang kalau
nanti ada jendela yang arahnya berbeda.

Satu hal yang ikut diperbaiki: label exit. Sebelumnya SL di level entry
setelah TP2 kena dilabeli `'trailing'`, padahal yang aktif bukan SL
berjalan. Sekarang labelnya `'beakeven'` kalau trailing dimatikan - supaya
perbandingan A/B tidak salah baca.

Cara mengukur ulang (tiga lengan: SL diam / SL bergerak / breakeven-saja):

```
python scripts/ukur_aturan_keluar.py --market crypto --varian tiga \
  --tickers BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD \
  --windows "2026-03-03:2026-06-01,2026-06-01:2026-09-01,2026-09-01:2026-11-30"

python scripts/ukur_aturan_keluar.py --market stock --varian tiga \
  --tickers BBCA.JK,BBRI.JK,TLKM.JK \
  --windows "2025-06-01:2025-12-01,2025-12-01:2026-06-01,2026-06-01:2026-11-30"
```

Regime gate (model exit 'tp1'):

| Pasar | Metrik | Gate mati | Gate hidup |
|---|---|---|---|
| Saham IDX (BBCA/BBRI/TLKM, 1h, 6 bulan) | expectancy | -0,07 %/trade | -0,11 %/trade |
| | total PnL | -5,4% | -8,6% |
| | win rate | 53% | 51% |
| Crypto (BTC/ETH/SOL/ADA/DOGE, 1h, 90 hari) | expectancy | -0,12 %/trade | -0,12 %/trade |
| | total PnL | -29,3% | -30,1% |
| | win rate | 52% | 51% |

Regime gate tidak membawa perbaikan di jendela yang diukur - di crypto
netral, di saham IDX justru sedikit lebih buruk. Karena itu tidak
dinyalakan default untuk trading sungguhan; kodenya tetap ada dan bisa
diukur ulang kapan saja.


#### 3.1.2 Gerbang tren harian - hasil ukur (1 November 2026)

Semua angka dari harness walk-forward dengan model exit 'signal' (tahan
sampai TP3/SL/timeout dengan SL bergerak - sama dengan bot live), fee
0,16%/putaran, horizon 40 bar, cooldown 12 bar, 17 ticker crypto
(BTC, ETH, SOL, ADA, DOGE, XRP, BNB, AVAX, LINK, DOT, LTC, ATOM, NEAR,
ARB, OP, FIL, INJ), harian, 2 tahun.

Ticker yang serinya rusak (lonjakan harga > 300% = skala harga berubah,
atau seri beku = ticker delist) **dilewati otomatis** oleh penjaga
`find_data_problems` - jadi tidak ada lagi daftar ticker yang dikecualikan
manual. Yang dilewati dicetak, dan supaya tidak kelihatan seperti
selisih tipis, tickernya juga tidak dihitung sebagai penyumbang
expectancy.
Standard error dihitung per ticker (cluster), jadi ticker yang lebih
ramai trade tidak menumbangkan hasil.

| Aturan | n | expectancy | t | ticker positif |
|---|---|---|---|---|
| Semua sinyal (tanpa gerbang) | 611 | -0,369 %/trade | -0,58 | 5/17 |
| BUY saja (tanpa gerbang) | 509 | -1,795 %/trade | -4,15 | 3/17 |
| SELL saja (tanpa gerbang) | 349 | +0,777 %/trade | +0,33 | 11/17 |
| Sinyal searah tren besar | 433 | -2,092 %/trade | -2,15 | 4/17 |
| BUY saat tren turun (beli dip) | 336 | -1,597 %/trade | -2,26 | 4/17 |
| **Gerbang: SELL saat tren naik** | **135** | **+5,677 %/trade** | **+4,28** | **14/17** |

Angka diukur ulang 29 November 2026 dengan harness yang sudah
diperbaiki (satu posisi per aset + isi di harga bar berikutnya + sinyal
yang ditolak tidak menelan slot cooldown). Jumlah trade turun drastis -
posisi yang saling tumpang tindih dulu dihitung sebagai trade terpisah -
dan bukti untuk aturan utama justru lebih kuat (t=+2,97 -> +4,28).

Expectancy per ticker untuk aturan utama (14 dari 17 positif):

| Ticker | %/trade |
|---|---|
| FIL-USD | +16,570 |
| AVAX-USD | +14,683 |
| ATOM-USD | +14,192 |
| DOT-USD | +12,909 |
| DOGE-USD | +10,638 |
| ADA-USD | +7,943 |
| LTC-USD | +7,768 |
| OP-USD | +5,675 |
| SOL-USD | +4,974 |
| LINK-USD | +4,197 |
| ETH-USD | +4,131 |
| XRP-USD | +3,586 |
| BTC-USD | +1,452 |
| BNB-USD | +0,722 |
| ARB-USD | -0,160 |
| INJ-USD | -2,154 |
| NEAR-USD | -2,245 |

Per jendela (pembagian Development/Test, dipotong di bar ke-475):

| Jendela | n | expectancy | t | ticker positif |
|---|---|---|---|---|
| 12 bulan pertama (bar < 475) | 79 | +2,151 %/trade | +1,15 | 8/17 |
| 8,5 bulan terakhir (bar >= 475) | 56 | +10,652 %/trade | +5,62 | 16/16 |
| 2 tahun penuh | 135 | +5,677 %/trade | +4,28 | 14/17 |

Arahnya penting: yang menang bukan "beli dip" (buy the dip di pasar
turun), tapi "jual rally di pasar naik". Membeli dip justru kalah
signifikan di tahun pertama (-3,64 %/trade, t=-4,47) - di pasar yang
turun terus, harga turun tidak berhenti di dip. Sinyal searah tren besar
jauh lebih buruk (-2,09 %/trade, t=-2,15, cuma 4 dari 17 ticker positif)
- jadi aturan mesin yang memberi bonus ke sinyal searah tren harus
dibalik.

Perhatikan juga: SELL saja tanpa gerbang (*+0,78 %/trade*, t=+0,33)
sudah sedikit positif, tapi jauh di bawah gerbangnya (*+5,68 %/trade*,
t=+4,28). Jadi yang menentukan bukan "jual saja", tapi "jual HANYA saat
tren harian naik".

Timeframe 1 jam (90 hari, 17 ticker, window yang sama) tetap negatif
walaupun digerbang, jadi intraday tidak memakai aturan ini:

| Aturan (1 jam, 90 hari) | n | expectancy | t |
|---|---|---|---|
| Semua sinyal | 4143 | -0,273 %/trade | -6,66 |
| Gerbang (melawan tren) | 1889 | -0,083 %/trade | -1,05 |

Yang dicoba dan DITOLAK (semua diukur dengan harness yang sama):

- Penjaga momentum ("jangan menangkap pisau jatuh"): tidak mengubah
  hasil di jendela mana pun.
- Filter kekuatan tren (ADX >= 20/25): DEV tetap negatif (-0,28 %) dan
  hasil 2 tahun tidak membaik berarti - tidak dipakai.
- Strategi Donchian breakout (dua arah): negatif di semua jendela.
- Mean-reversion berbasis RSI: negatif di semua jendela.
- Hanya sinyal REVERSAL: -3,05 %/trade selama 2 tahun.

Batasnya, apa adanya:

- 135 trade dalam 2 tahun itu sampel tipis; t=+4,28 berarti "kemungkinan
  besar bukan kebetulan", bukan "pasti".
- Kalah di 3 dari 8 kuartal. Yang paling menyakitkan 2025Q1 (-10,4 %):
  aturan ini pola mean-reversion, dan mean-reversion pecah saat pasar
  jatuh tajam. Kalau pasar masuk fase crash, expectancy aturan ini
  bisa negatif lagi.
- Sinyal SELL berarti "jual rally". Untuk yang tidak bisa shorting,
  maknanya keluar dari posisi, bukan membuka short.
- Biaya short di bursa derivatif (funding) tidak dimodelkan di harness.

Cara mereproduksi (skrip ini memakai harness yang sama dengan bot dan
menghitung statistiknya sendiri, jadi angkanya bisa diulang):

```
# aturan utama + perbandingan jendela
python scripts/ukur_gerbang_tren.py --period 2y --split-bar 475 --per-ticker

# lengan pembanding
python scripts/ukur_gerbang_tren.py --period 2y --arm all
python scripts/ukur_gerbang_tren.py --period 2y --arm buy_only
python scripts/ukur_gerbang_tren.py --period 2y --arm sell_only
python scripts/ukur_gerbang_tren.py --period 2y --arm with_trend
python scripts/ukur_gerbang_tren.py --period 2y --arm buy_dip
```

Ticker: BTC-USD,ETH-USD,SOL-USD,ADA-USD,DOGE-USD,XRP-USD,BNB-USD,AVAX-USD,
LINK-USD,DOT-USD,LTC-USD,ATOM-USD,NEAR-USD,ARB-USD,OP-USD,FIL-USD,INJ-USD
(ticker dengan seri rusak dilewati otomatis oleh penjaga
`find_data_problems`).


#### 3.2 Daftar Harga Saham
- Menampilkan harga real-time dari saham-saham populer
- Perubahan harga hari ini (%)
- Status: naik/hurun

#### 3.3 Watchlist Pribadi
- User bisa menambah/menghapus saham ke watchlist
- Notifikasi ketika ada sinyal untuk saham di watchlist

#### 3.4 Portfolio Tracker (Sederhana)
- Catat harga beli dan jumlah lot
- Hitung unrealized P/L

#### 3.5 Resolusi Simbol Crypto di Luar Daftar Pair

Daftar crypto yang dipantau bot = 250 koin teratas CoinGecko (by market
cap). Token yang lebih kecil (mis. `TAKE` = OVERTAKE, rank ~670) tidak
pernah masuk daftar itu, dan tanpa langkah tambahan `/analisa` untuk simbol
seperti itu selalu jatuh ke jalur saham lalu berakhir dengan pesan "saham
tidak ditemukan" - padahal itu bukan saham.

- Simbol yang tidak dikenal dicocokkan lewat `/search` CoinGecko (1 request)
  setelah data saham gagal diambil
- Yang dipilih: koin dengan simbol **persis sama** dan market cap terbesar
  di antara yang cocok (simbol dobelexist, mis. `TAKE`)
- Hasil resolusi disimpan di `data/crypto_symbol_cache.json` (umur 7 hari),
  jadi restart tidak perlu request `/search` lagi
- Koin yang diresolusi **tidak** masuk daftar pair yang discan - hanya
  dipakai untuk `/analisa`, supaya jumlah sinyal ke user tidak bertambah
- Alias yang diterima: `TAKE`, `TAKE-USD`, `TAKEIDR`. Akhiran `IDR`
  dibuang: di bot IDR cuma konversi tampilan, bukan mata uang quote
- Saham IDX selalu didahulukan - ticker yang ada di daftar IDX tidak pernah
  dialihkan ke crypto, dan data crypto untuk simbol hasil resolusi diambil
  langsung dari CoinGecko (id-nya pasti aset yang benar, tidak bisa tertukar
  dengan aset lain yang simbolnya sama di Yahoo Finance)

#### 3.6 Notifikasi Crypto per Arah (LONG / SHORT)

Notifikasi crypto dipecah per arah, jadi user pilih sendiri:

| Setting | Isi |
|---------|-----|
| Rekom Beli Crypto (`notif_crypto_long`) | Sinyal LONG - rekomendasi beli |
| Rekom Jual Crypto (`notif_crypto_short`) | Sinyal SHORT - rekomendasi jual |

Aturannya:

- Mati default untuk keduanya. Notifikasi yang tidak diminta user hanya
  menambah kebisingan, dan notifikasi short yang judulnya "CRYPTO SCAN"
  bikin ambigu (bukan penanda scan, tapi sinyal jual).
- Sinyal yang arahnya tidak diaktifkan user **dilewati**, dan tidak
  disimpan sebagai posisi aktif - kalau disimpan, user tetap dapat
  notifikasi exit-nya (SL / breakeven / trailing) padahal tidak mau.
- Posisi yang arahnya dimatikan setelah terbit ditutup tanpa notifikasi,
  dengan alasan yang sama.
- User yang sebelumnya punya `notif_crypto=1` otomatis dapat
  `notif_crypto_long=1` (rekomendasi beli yang mereka terima selama ini
  tidak hilang). `notif_crypto_short` tetap opt-in.
- Master `notif_crypto` tidak dipakai lagi sebagai gerbang; notifikasi
  crypto aktif kalau salah satu dari dua arah di atas aktif.

#### 3.7 Arah posisi: saham long-only, crypto dua arah

**Saham (IDX) long-only.** Short selling di BEI terbatas: hanya saham di
daftar short-sell, dan butuh akun margin. Bot tidak membuka posisi short
untuk saham.

- Notifikasi saham hanya **BUY, TP1, TP2, TP3, dan SL**. Sinyal JUAL
  saham **tidak dinotifikasi sama sekali** - short selling di BEI
  terbatas, jadi tidak ada posisi yang bisa dibuat dari sinyal itu, dan
  notifikasi jual cuma menambah kebisingan.
- Sinyal JUAL tidak juga jadi kandidat scan (jadi tidak menempati slot
  TOP 3 dan tidak memblokir sinyal BELI untuk ticker yang sama).
- Sinyal **BELI** saham jadi posisi yang dipantau: TP1/TP2/TP3/SL
  seperti biasa.
- Posisi short saham yang terlanjur tercatat (dari versi lama) ditutup
  **tanpa notifikasi** - posisinya tidak pernah ada di bursa user.

**Crypto tetap dua arah** (LONG/SHORT), dengan opt-in per arah (3.6).

Posisi SHORT (jual) punya level yang terbalik dari LONG (beli): SL di
**atas** entry (risiko harga naik), target di **bawah** entry (harga harus
turun). Notifikasi yang ditulis dengan konvensi LONG bikin user salah
baca - contoh nyata: sinyal SHORT BELI (entry 238) dibales "SAHAM TP3
TERCAPAI! Gain: +22.7% → -16.7%" padahal harga turun ke 198 dan posisinya
**untung** 16,8%.

Aturan tampilan:

- Arah posisi selalu ditulis di judul notifikasi TP/exit crypto
  (`(SHORT/JUAL)`) dan di baris posisi ("Posisi SHORT (jual) - profit
  kalau harga TURUN, SL kalau harga naik").
- Persentase SL dan TP mengikuti arahnya. Untuk short: SL ditulis
  "risiko X%" (bukan "+X%"), target ditulis sebagai jarak ke bawah.
- TP3 menutup posisi penuh, jadi notifikasi menampilkan **P/L
  realisasi**, bukan rentang rencana SL→TP3. TP1/TP2 (jual sebagian)
  tetap menampilkan rencana level.
- Sinyal jual crypto punya judul sendiri ("REKOMENDASI JUAL"), tidak
  pernah tercampur dengan sinyal beli.

#### 3.8 Penyimpanan sinyal (riwayat)

Setiap sinyal punya **barisnya sendiri** di tabel `signals`. Dulu key-nya
cuma `CRYPTO_{ticker}_{user}` dan ditulis dengan `INSERT OR REPLACE` -
sinyal berikutnya untuk aset yang sama **menghapus** baris lama,
lengkap dengan outcome, jam TP/SL, dan harga exitnya. Di DB produksi
28 November 2026 itu berarti **83% baris riwayat hilang**
(`sqlite_sequence` 2564 vs 441 baris), jadi statistik win-rate di `/stats`
hanya menghitung sisa-sisanya.

Sekarang:

- Key sinyal unik per instances sinyal:
  `{PREFIX}_{ticker}_{user}_{timeframe}_{timestamp}_{urut}`. Timeframe ikut
  masuk, jadi ganti timeframe tidak menimpa sinyal yang lama.
- Penulisan pakai `INSERT ... ON CONFLICT(key) DO UPDATE` - kalau key-nya
  sudah ada, datanya diperbarui tapi **outcome, jam TP, jam tutup, dan
  harga exit tidak disentuh**.
- Cooldown dicek lewat **isi** baris (ticker + user + timeframe, yang
  terbaru), bukan lewat kunci dict - karena satu aset bisa punya banyak
  baris riwayat.
- Kalau user ganti timeframe saat posisinya masih hidup, posisi lama
  ditutup dengan outcome `superseded` (dicatat, bukan dihapus) dan tidak
  dipantau lagi. Jadi tetap satu posisi aktif per aset, tapi riwayatnya
  tidak hilang.
- Riwayat di DB disimpan **90 hari** (`db.prune_signal_history`), lalu
  dihapus. Baris yang masih dipantau (`open`/`tp1`/`tp2`) tidak pernah
  disentuh.

Auto-save (tiap 5 menit) menulis ulang baris yang sama, jadi kolom
`score` dan `reason` harus diteruskan dari state in-memory - kalau tidak,
keduanya jadi kosong dan riwayat yang disimpan tidak berguna.

#### 3.9 Provider data tidak boleh memblokir event loop

Semua ambil data harga (Yahoo, CoinGecko, TradingView, Finnhub) itu
**blocking**: request HTTP + nunggu slot limiter. Kalau dipanggil
langsung di dalam fungsi async, event loop bot tertahan selama fetch -
bot tidak bisa balas command Telegram, dan notifikasi TP/SL (termasuk
yang crypto) ikut terlambat.

Aturannya: panggilan provider di dalam fungsi `async` **harus** dibungkus
`asyncio.to_thread`. applying:

| Job | Pemanggilan | Cara |
|---|---|---|
| Scan saham (`scan_ticker`) | `get_stock_data_with_fallback` | `to_thread` |
| Cek TP/SL saham | `get_stock_data_combined` | `to_thread` |
| Alert harga saham (tiap menit) | `get_stock_data_combined` | `to_thread` |
| Alert favorit saham | `get_stock_data_combined` | `to_thread` |
| Scan crypto | `get_crypto_data` | `to_thread` (sejak dulu) |
| Kurs USD/IDR (7 tempat) | `get_usd_idr_rate` | `to_thread` |
| Chart `/chart` | `generate_*_chart` | `to_thread` |

Efeknya diukur (4 ticker saham, Yahoo lambat 3 detik/ticker):

| | Durasi scan | Event loop |
|---|---|---|
| blocking (dulu) | 12,0 detik | **0 heartbeat/detik** - bot beku total |
| `to_thread` (sekarang) | 3,0 detik | 94 heartbeat/detik |

Jadi perbaikannya bukan cuma membebaskan event loop - scan-nya juga
**4x lebih cepat**, karena fetch beberapa ticker jalan paralel di thread
alih-alih berurutan sambil memblokir.

`asyncio.wait_for` hanya bisa memutus timeout kalau coroutine-nya punya
titik await. Dulu `scan_ticker` tidak punya satu pun await, jadi
timeout 30 detik di sana tidak pernah berlaku - fetch yang macet
memblokir scan selamanya. Sekarang fetch-nya di thread, jadi ada titik
await yang bisa dipotong.

**How to apply:** `tests/test_event_loop.py` punya penjaga yang memindai
seluruh repo - setiap panggilan provider di dalam fungsi async harus
terbungkus `to_thread`. Kalau ada penambahan jalur baru, penjaga itu
yang akan menggigit.

#### 3.10 Bot yang mati harus kelihatan

Dua hal yang dulu tidak ada:

**1. `main()` keluar dengan kode non-zero kalau gagal start.**
Dulu exception apa pun di `main()` berakhir dengan exit code 0, jadi
systemd (`Restart=on-failure`) menganggapnya "berhenti normal" dan
**tidak pernah menyalakan ulang bot yang sudah mati**. Sekarang `main()`
mengembalikan 1 dan kode itu diteruskan ke exit process. Unit systemd
punya `StartLimitBurst=5`/`StartLimitIntervalSec=300` supaya restart
berhenti setelah 5 kali dalam 5 menit (terlalu banyak percobaan) dan
health check yang mengirimi alert.

**2. Health check bisa membedakan "bot hidup" dari "bot diam".**
`getMe` ke Telegram tetap **berhasil** walau bot-nya macet atau sedang
berebut `getUpdates` dengan instance lain. Jadi check berbasis API saja
tidak cukup - bot yang diam dilaporkan "sehat".

Sekarang ada **heartbeat**: job scheduler menulis `data/heartbeat.json`
tiap menit. Health check membacanya:

| Kondisi | Status | Exit |
|---|---|---|
| Heartbeat segar (< 5 menit) | healthy | 0 |
| Heartbeat belum ada (bot baru start) | degraded | 1 |
| Heartbeat basi (> 5 menit) | **down** | 2 |
| Error Conflict Telegram baru | degraded | 1 |

Health check juga memberi tahu kalau statusnya 'degraded' - bukan cuma
'down' seperti dulu. degraded = bot hidup tapi ada masalah nyata
(event loop macet, lock file mati, atau dua instance berebut token).
Alert-nya dikirim setelah 2 siklus berturut-turut supaya tidak
berkejut-kejut, lalu diulang setiap 30 siklus.

Deteksi dua instance: `main.py` menghitung error `Conflict` Telegram
("terminated by other getUpdates") dan jumlahnya disimpan di heartbeat.
Health check membandingkan dengan baseline sebelumnya - kalau naik,
berarti ada instance lain yang pakai token sama. Gejalanya: satu
instance diam total, user tidak dapat jawaban.

Health check yang dipakai saat deploy memakai `--no-alert`: heartbeat bot
yang baru belum ada saat deploy, jadi statusnya bisa 'degraded' sementara
dan alert-nya jadi palsu.

### 3.11 Chart TradingView-style

`/chart [KODE] [TIMEFRAME] [PERIOD]` (alias `/c`) mengirim **foto PNG**
di dalam chat Telegram. Tombol **📊 Chart** di hasil `/analisa` memanggil
command yang sama.

Tampilannya meniru widget "Advanced Chart" TradingView (1080x900 px):

```
┌───────────────────────────────────────────────┬────────┐
│ BTC · 1h · Crypto  ●  [Indicative data]        │        │
│ O59.189.65 H59.343.61 L59.185.88 C59.273.63   │        │
│ BB 20 2   59.325.79  59.674.54  58.977.04    │        │
│ VPVR Number Of Rows 48 Up/Down 70  22.499B ...│        │
├───────────────────────────────────────────────┤ harga  │
│ candlestick + BB + MA, dengan VPVR sebagai   │  ┤     │
│ overlay di kanan (kuning = bar naik,          │ badge │
│ biru muda = bar turun)                        │  ┤     │
├───────────────────────────────────────────────┴────────┤
│ RSI 14 SMA 14  42.02   (fill lavender, badge ungu)     │
├─────────────────────────────────────────────────────────┤
│ MACD 12 26 close 9  +30.03 -184.4 -214.5  (badge kanan)│
└─────────────────────────────────────────────────────────┘
```

Detail yang ditiru:

- **Header 4 baris** dengan urutan TradingView: simbol + timeframe +
  bursa (+ titik hijau), lalu OHLC, lalu Bollinger Band, lalu VPVR.
  Warna angka OHLC mengikuti arah bar terakhir (merah kalau turun).
  Baris BB urut **basis (oranye), atas (biru), bawah (biru)**.
- **Badge "Indicative data"** di header. Data kita dari Yahoo
  (closing/tertunda), jadi badge ini jujur soal asal data - bukan
  real-time seperti TradingView.
- **VPVR** digambar sebagai overlay di panel harga, tumbuh dari tepi
  kanan ke kiri - tiap level harga dipisah jadi volume bar naik (kuning)
  dan volume bar turun (biru muda). Panel RSI/MACD tetap memakai lebar
  penuh. Levelnya 48 (TradingView 24) supaya profilnya tidak terlihat
  bolong - makin halus, makin jelas.
- **Skala harga di kanan** dengan badge berwarna: biru = BB atas/bawah,
  oranye = basis, merah = harga terakhir, abu = close sebelumnya. Badge
  yang tumpang tindih disorhkan (TradingView juga begitu) supaya close
  terakhir dan close sebelumnya tetap terbaca dua-duanya.
- **Sumbu waktu** di jam bulat dengan nomor hari saat tanggalnya berganti
  (`25, 06:00, 12:00, 18:00, 26, ...`).
- **Grid** TradingView: garis horizontal tipis, garis vertikal
  putus-putus.
- **Tag `@SignalOchobot`** di ujung kanan baris **O H L C** di header,
  sedikit lebih besar dari teks header (15 pt vs 11 pt).
- **History ekstra dimuat di belakang**. RSI(14), MACD(26+9), BB(20) dan
  MA50 butuh bar-bar sebelumnya - kalau indikatornya dihitung dari data
  yang sudah dipotong, garisnya mulai dari tengah chart dan tepi kiri
  kelihatan bolong. Sekarang Yahoo diambil dengan rentang lebih lebar,
  indikator dihitung dari histori penuh, lalu bar yang tidak ditampilkan
  dipotong. Sama seperti TradingView. Volume profile tetap dihitung dari
  rentang yang tampil (VPVR = *visible range*).
- **Dua moving average**: MA20 oranye (tren jangka pendek) dan **MA50
  merah** (tren jangka panjang). MA50 butuh 50 bar riwayat, jadi di
  chart 5 hari 1h (120 bar) garisnya masih muncul di ~70 bar terakhir,
  dan di chart pendek 2 hari (48 bar 1h) hampir tidak terlihat.
- **Sumbu waktu** memakai langkah bulat sesuai rentang chart, sama
  seperti TradingView: chart 15 menit 2 hari -> tick per 6 jam
  (`28, 04:00, 08:00, ..., 29`), chart 1 jam 5 hari -> tick per hari
  (`25, 26, 27, 28, 29`). Nomor hari muncul di tick yang hari
  berubahnya.

Karena chart ini dibaca di layar HP, ukurannya **1080x900 px** (bukan
800x720). Tebal tipisnya garis **beda antara panel**:

- **Panel RSI dan MACD**: garisnya **tebal** (RSI 1.8, MACD 1.6) - panel
  itu cuma berisi satu garis, kalau tipis tidak kelihatan sama sekali.
- **Panel harga**: garis overlaynya **tipis** (BB 0.9, MA20 1.1, MA50 1.0,
  garis POC 0.9, garis harga terakhir 1.0) - panel harga penuh candle,
  kalau garisnya tebel candle-nya hilang di baliknya.

Indikator dihitung dengan fungsi yang **sama** dengan mesin sinyal
(`utils/indicators.py`), jadi angka di chart sama dengan yang dipakai
bot menghitung TP/SL - dan karena datanya sama, harga di chart cocok
dengan harga di pesan sinyal.

Render matplotlib + request Yahoo jalan di `asyncio.to_thread` - kalau
inline, event loop bot tertahan selama render.

### 3.11.1 Chart di notifikasi

Chart ikut di **dua** jenis notifikasi saja. Choosenya berdasarkan
frekuensi nyata, bukan tebakan:

| Notifikasi | Frekuensi | Chart? |
|---|---|---|
| Sinyal entry (BUY/SELL) | 17–64/hari | **hanya kualitas STRONG** |
| Rekomendasi pagi + BSJP | 2/hari | tidak |
| TP1 / TP2 / TP3 / SL / BE | ikut exit (89 posisi masih `open`) | tidak |
| **Alert "target tercapai"** | per target, bukan per scan | **ya** |

Alasannya:

- **Sinyal entry** = nilai keputusannya paling tinggi (user mau lihat
  struktur tren & level S/R sebelum masuk), tapi volumenya 40/hari -
  jadi hanya kualitas **STRONG** yang dikasih chart. Kualitas WEAK dan
  MODERATE tetap teks saja.
- **Alert "target tercapai"** = pesannya *"Saatnya take profit atau
  hold?"* - itu persis pertanyaan yang dijawab grafik. Volume rendah,
  dan tidak menambah notifikasi baru.
- **TP/SL** tidak dikasih chart: teksnya sudah jelas ("TP3 kena +4,2%"),
  frekuensinya tinggi, dan saat exit user butuh aksi cepat - bukan
  gambar.
- **Pagi & BSJP** tidak dikasih chart: daftarnya 10 ticker, jadi 10
  gambar sekaligus = spam. Chart-nya tetap bisa diambil sendiri lewat
  `/chart` atau tombol 📊 Chart.

Mekanismenya (`handlers/scheduler/_common.py::kirim_notif_dengan_chart`):

- Chart jadi **foto**, pesan notifikasi jadi **caption** - jadi tidak
  menambah jumlah pesan.
- Kalau caption > 1024 karakter (batas Telegram), foto dikirim tanpa
  caption lalu teksnya dikirim terpisah.
- **Chart gagal tidak boleh membuat notifikasi hilang.** Kalau data
  tidak ada, matplotlib meledak, atau Telegram menolak foto, pesan
  teksnya tetap dikirim. Sinyal yang hilang jauh lebih buruk daripada
  chart yang hilang.
- Interval chart mengikuti timeframe sinyal, tapi periodnya dibatasi
  supaya jumlah bar-nya masuk akal (5 menit sebulan = 8640 bar, yang di
  gambar 900px cuma jadi gumpalan).

### Commands
- `/start` - Memulai bot dan menampilkan menu
- `/sinyal` (alias `/pagi`, `/morning`) - Rekomendasi pagi
- `/harga` (alias `/price`) - Daftar harga saham populer
- `/favorit` (alias `/fav`) - Lihat watchlist + target harga
- `/add [kode] [harga]` - Tambah ke watchlist, dengan target harga (alert)
- `/remove [kode]` - Hapus dari watchlist
- `/analisa [kode]` - Analisa teknikal lengkap
- `/crypto` - Sinyal crypto
- `/bsjp` - Rekomendasi BSJP
- `/tf [interval]` - Ganti timeframe
- `/notifikasi` (alias `/notif`) - Menu pengaturan notifikasi
- `/portfolio` (alias `/pf`) - Lihat portfolio tracker
- `/buy [kode] [harga] [lot]` - Catat posisi beli
- `/sell [kode] [lot]` - Catat posisi jual
- `/chart [kode] [tf] [periode]` - Buat chart
- `/stats` (alias `/stat`) - Statistik sinyal
- `/health` (alias `/status`) - Status bot
- `/help` (alias `/bantuan`) - Daftar perintah

### Data Source
- Yahoo Finance API untuk data harga saham IDX
- Format kode: ^JKL (untuk indeks) atau JSX (contoh: BBCA.JK)

## 4. Technical Stack

- **Language:** Python 3.10+ (VM produksi: 3.10; CI: 3.10 & 3.12)
- **Library:** python-telegram-bot
- **Data:** yfinance (Yahoo Finance)
- **Database:** SQLite (untuk user data)
- **Hosting:** Cloud run / VPS

### 4.1 CI & deploy

Gerbang di CI dan deploy dijaga oleh `tests/test_ci_config.py` - jadi
konfigurasi ini tidak bisa diam-diam berubah.

**`test.yml`** (jalan di push & pull request):

| Yang dijaga | Kenapa |
|---|---|
| Matrix Python 3.10 + 3.12 | 3.10 = versi di VM produksi; 3.12 = versi yang dipakai devs |
| `pytest --timeout=120` | Test yang macet gagal dalam 2 menit, bukan menggantung sampai job timeout (10 menit) dan tidak jelas test mana penyebabnya |
| `pytest --cov-fail-under=70` | Coverage saat ini 80% - ada ruang, tapi jangan turun diam-diam |
| `mypy .` | Config sudah ada di `mypy.ini` (dulu tidak pernah dijalankan - dan langsung menemukan bug: `--compare gate` crash) |
| `permissions: contents: read` | Token CI tidak perlu lebih dari baca repo |

**`deploy.yml`** (manual dispatch):

- **Test jalan SEBELUM deploy.** Dulu workflow test (`test.yml`) jalan
  sendiri dan hasilnya tidak terikat ke workflow deploy - jadi commit
  yang test-nya gagal tetap bisa dikirim ke produksi. Sekarang deploy
  menjalankan test + mypy sendiri di job yang sama, jadi tidak ada
  celah antara "test lulus" dan "deploy".
- SHA yang di-deploy divalidasi (`^[0-9a-f]{7,40}$`).
- Health check + rollback otomatis jalan dengan `always()`, jadi tetap
  dicek walau deploy gagal.

**`requirements.txt`** memakai **batas atas versi mayor**
(`pandas>=2.0.0,<4.0`, `yfinance>=0.2.0,<2.0`, ...). Rilis besar tidak
bisa diam-diam masuk ke produksi - perubahan perilaku pandas atau
yfinance bisa mengubah angka sinyal dan hasil backtest.

### 4.1.1 Lock file: CI dan produksi wajib versi sama

Batas atas versi mayor **belum cukup** untuk reproducible. Bot berjalan
di container dengan image yang dibangun untuk bot lain (Zulip) lalu
dipakai ulang, jadi dependency bot **bukan** hasil `pip install -r
requirements.txt`. Kenyataannya:

| | Container bot (produksi) | CI (dari requirements.txt) |
|---|---|---|
| pandas | 2.3.3 | 3.0.3 |
| numpy | 2.2.6 | 2.4.4 |
| yfinance | 1.8.0 | 1.3.0→1.8.0 |

Artinya CI bisa menguji env yang **bukan** env produksi - ada kelas bug
yang lolos CI lalu rusak di produksi. (Diperiksa: output indikator
RSI/MACD/BB/MA di dua env itu identik sampai 10 desimal, jadi saat ini
belum ada perbedaan angka - tapi itu karena kebetulan, bukan karena
dijamin.)

Sekarang ada **`requirements-lock.txt`**: versi eksak yang dipakai bot.
CI (dan deploy) install dari lock file itu, dan `scripts/cek_env.py`
membandingkan versi yang terpasang dengan lock file:

```
python scripts/cek_env.py            # cek, keluar 1 kalau beda
python scripts/cek_env.py --tulis    # tulis ulang dari env yang terpasang
```

Smoke test ikut memeriksanya, jadi penyimpangan versi di produksi
ketahuan **sebelum deploy**, bukan sesudah.

### 4.1.2 Deploy script & verifikasi

`deploy/ci-deploy.sh` mencatat versi dependency yang benar-benar
ter-resolve di log deploy, jadi kalau ada yang berubah, kelihatan.

`ollama` dihapus dari requirements - tidak ada kode yang memakainya.

`requirements-test.txt` memuat `types-requests` supaya pengecekan tipe
requests tidak bergantung versi `requests` yang kebetulan terpasang.
Tanpa stub itu, mypy di laptop bisa buta untuk semua kode yang
menyentuh requests - error yang sama lolos lokal tapi merah di CI.

### 4.1.3 Smoke test (data live)

Unit test menjawab "apakah kode ini salah untuk data yang sudah
dipotong". Smoke test (`scripts/smoke_test.py`) menjawab pertanyaan
yang lain: **apakah pipeline-nya benar-benar jalan di environment baru,
dengan data dari provider sungguhan.**

Yang diperiksa:

| Cek | Yang jadi ketahuan |
|---|---|
| TLS ke `api.telegram.org` | CA bundle runner/server usang - bot di produksi akan gagal diam-diam (URL health check memuat token) |
| Bentuk token bot | Token salah set / belum diisi |
| `getMe` | Token ada tapi ditolak Telegram |
| Data live Yahoo + CoinGecko | Provider berubah bentuk respons, atau daftar pair gagal dimuat |
| Mesin sinyal dari data live | Indikator rusak oleh data provider |
| TP/SL dari data live | Level tidak berurutan atau SL di sisi yang salah |
| Aturan keluar | SL tidak bergerak ke entry setelah TP1 |
| Notifikasi dirender | Formatter tidak kuat data nyata |
| Chart dirender | Matplotlib patah di environment baru |
| Toggle "Alert Favorit" | User yang mematikan toggle tetap dikirimi alert |

Status tiap cek: **PASS**, **SKIP** (butuh provider yang sedang
bermasalah - bukan bug kode), atau **FAIL** (kode kita yang rusak).
Provider yang rate limit dilaporkan SKIP, bukan FAIL - kalau tidak, job
ini jadi noise dan orang lalu mengabaikannya.

Job `smoke.yml` jalan di setiap push ke `master`, dan `deploy.yml`
menjalankannya sebagai gerbang **sebelum** langkah deploy. Kalau gagal,
langkah diagnostik `--offline` jalan supaya kelihatan apakah masalahnya
di kode atau di jaringan.

Dijalankan manual:

```
python scripts/smoke_test.py            # dengan data live
python scripts/smoke_test.py --offline  # tanpa jaringan
python scripts/smoke_test.py --json     # output JSON
```

Smoke test tidak pernah mengirim pesan ke user sungguhan - semua
pengiriman lewat bot palsu.

### 4.2 Verifikasi TLS

Semua koneksi keluar memverifikasi sertifikat. **Health check** ke
Telegram memakai URL `https://api.telegram.org/bot<TOKEN>/...` - token bot
ada di dalam URL, jadi kalau sertifikatnya tidak dicek, siapa pun di
antara bot dan Telegram bisa membaca token itu dan mengirim pesan
seolah-olah dia bot.

Dulu health check memakai `check_hostname = False` + `ssl.CERT_NONE` -
cara "perbaikan" yang salah kalau sertifikatnya bermasalah. Sekarang:

- `ssl.create_default_context()` (verifikasi hidup), tanpa modifikasi.
- Kalau sertifikatnya memang bermasalah, error-nya menyebut penyebab
  dan cara memperbaikinya (`sudo apt-get install --reinstall
  ca-certificates`) - bukan diam-diam turun ke koneksi tanpa verifikasi.
- `deploy/ci-deploy.sh` punya preflight: sebelum deploy, dicek apakah
  interpreter bisa melakukan koneksi TLS terverifikasi ke Telegram. Kalau
  tidak, deploy dibatalkan dengan pesan yang jelas.
- `tests/test_tls_verification.py` memindai seluruh repo (lewat AST, jadi
  komentar dan teks tidak ikut terhitung) dan gagal kalau ada kode yang
  mematikan verifikasi TLS.

### 4.3 Deploy script

`deploy/deploy.sh` (path manual) pernah punya `EOF` nyasar di akhir
file - dieksekusi sebagai perintah dan bikin script keluar dengan
kode 127. Sekarang dibersihkan, dan `tests/test_ci_config.py` menjaga
supaya perintah nyasar tidak masuk lagi.

`deploy/ci-deploy.sh` (path yang dipakai GitHub Actions) diuji oleh
`tests/test_ci_deploy_script.py`: deploy commit, health check, rollback
otomatis, **deteksi path & service**, dan preflight. Test-nya mencari
bash yang benar-benar bisa jalan - di Windows, `bash` di PATH sering berarti
WSL yang tidak punya `/bin/bash`, jadi test-nya gagal bukan karena
script-nya salah.

**Path bot dan nama service dideteksi sendiri.** Konvensi di server
berbeda-beda:

| Sumber | Path | Service |
|---|---|---|
| `deploy.sh` (setup manual) | `/home/ubuntu/Trading-Bot` | `ochobot` |
| `deploy/bot-saham.service` | `/home/ubuntu/bot-saham` | `bot-saham` |

Kalau script deploy menebak, dia akan `cd` ke folder yang kosong atau
restart service yang tidak ada. Sekarang `ci-deploy.sh` membaca unit
systemd untuk mencari nama service dan `WorkingDirectory`/`ExecStart`-nya,
dan menebak dari daftar kandidat kalau unit tidak punya. Env `BOT_DIR`/
`SERVICE` tetap bisa dipakai untuk memaksa.

**Preflight.** `bash deploy/ci-deploy.sh preflight` menampilkan path bot,
nama service, interpreter, remote git, dan status sudo - tanpa mengubah
apa pun. `deploy.yml` menjalankannya sebelum deploy, jadi masalah konfigurasi
muncul sebagai pesan jelas, bukan sebagai kegagalan di tengah jalan.

## 5. Acceptance Criteria

1. ✅ Bot dapat menerima command /start dan menampilkan menu
2. ✅ Command /signal menampilkan minimal 5 sinyal saham
3. ✅ Command /price menampilkan harga minimal 10 saham populer IDX
4. ✅ User dapat menambah/menghapus watchlist
5. ✅ Format pesan mudah dibaca dengan emoji
6. ✅ Bot menangani error dengan baik (saham tidak ditemukan, API error)
