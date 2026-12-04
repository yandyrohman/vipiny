# Vipiny

VPN pribadi untuk GNOME. Vipiny tidak memakai server VPN pihak ketiga: aplikasi ini
membuat VPS baru di akun **DigitalOcean** atau **Vultr** milikmu, memasang OpenVPN di
VPS itu lewat SSH, lalu menghubungkan laptopmu. Kalau sudah tidak dipakai, hapus VPS-nya
dengan satu klik supaya tagihan berhenti.

<p align="center">
  <img src="docs/main.png" width="360" alt="Jendela utama: koneksi aktif dengan timer dan bandwidth">
  <img src="docs/create.png" width="360" alt="Membuat VPN baru: pilih provider, negara, ukuran">
</p>

## Fitur

- Masukkan token API DigitalOcean dan/atau Vultr (disimpan di GNOME Keyring).
- Pilih negara/kota dan ukuran VPS yang tersedia, lengkap dengan harga per jam dan per bulan.
- Instalasi OpenVPN otomatis lewat SSH: PKI sendiri (EC), `tls-crypt`, NAT, semua traffic
  dan DNS lewat VPN.
- Koneksi lewat NetworkManager, jadi juga muncul di menu jaringan GNOME.
- Timer lama koneksi, total download/upload dan kecepatan saat ini.
- Per VPS: lama jalan, perkiraan biaya sejauh ini, total bandwidth yang sudah terpakai.
- Ikon di top bar: hubungkan/putuskan tanpa membuka jendela.
- **Buka Browser VPN**: buka Google Chrome yang lewat VPS itu, tanpa menghubungkan VPN untuk
  seluruh laptop. Hanya Chrome tersebut yang memakai IP VPS; aplikasi lain dan Chrome biasa
  tetap pakai internet biasa. Bisa dibuka beberapa sekaligus lewat VPS yang berbeda.
- Hanya VPS buatan Vipiny yang ditampilkan (tag `vipiny`; namanya acak dua kata, mis. `mawar-merah`). VPS lain di
  akunmu tidak pernah ditampilkan atau disentuh.

## Install

```bash
git clone https://github.com/yandyrohman/vipiny.git
cd vipiny
./install.sh
```

Butuh Python 3, GTK 4, libadwaita ≥ 1.5, libsecret, NetworkManager + plugin OpenVPN, dan
OpenSSH. Di Ubuntu/Debian `install.sh` memasang yang kurang via `apt`. Ikon top bar butuh
extension **AppIndicator** (sudah aktif bawaan di Ubuntu; di GNOME lain pasang
"AppIndicator and KStatusNotifierItem Support").

Jalankan tanpa install: `./bin/vipiny`. Hapus: `./uninstall.sh`.

## Cara mendapatkan token API

Langkah ini juga ada di dalam aplikasi: menu ☰ → **Akun API** → **Cara mendapatkan token**.

### DigitalOcean

1. Login ke [cloud.digitalocean.com](https://cloud.digitalocean.com).
2. Di menu kiri paling bawah, klik **API**
   (atau langsung buka [halaman token](https://cloud.digitalocean.com/account/api/tokens)).
3. Di tab **Tokens**, klik **Generate New Token**.
4. Isi nama (misal `vipiny`) dan pilih masa berlaku.
5. Scopes: pilih **Full Access**, atau **Custom Scopes** dengan akses ke `droplet`,
   `ssh_key`, `region`, `size`, `image`, `tag` dan `account`.
6. Klik **Generate Token**, lalu salin token `dop_v1_…`. Token cuma ditampilkan sekali.
7. Di Vipiny, tempel di kolom **Token API** bagian DigitalOcean lalu tekan ✓.

### Vultr

1. Login ke [my.vultr.com](https://my.vultr.com).
2. Buka **Account → API** ([langsung](https://my.vultr.com/settings/#settingsapi)).
3. Klik **Enable API** kalau belum aktif.
4. Di **Access Control**, tambahkan IP publik kamu (`x.x.x.x/32`) atau klik
   **Allow All IPv4**. Tanpa ini Vultr menolak request dari aplikasi.
5. Salin **API Key** yang tampil.
6. Di Vipiny, tempel di kolom **Token API** bagian Vultr lalu tekan ✓.

<p align="center"><img src="docs/accounts.png" width="360" alt="Dialog Akun API dengan tutorial token"></p>

## Cara kerja

1. Vipiny membuat SSH key khusus (`~/.config/vipiny/id_ed25519`) dan mendaftarkannya ke
   akun provider.
2. VPS Ubuntu LTS dibuat dengan tag `vipiny`.
3. Setelah VPS menyala, Vipiny SSH ke VPS dan menjalankan
   [`vipiny/install-openvpn.sh`](vipiny/install-openvpn.sh): OpenVPN di UDP 1194, subnet
   `10.66.0.0/24`, NAT ke internet.
4. Profil `.ovpn` disimpan di `~/.config/vipiny/servers/` dan diimpor ke NetworkManager
   sebagai koneksi `vipiny-<provider>-<id>`.
5. Bandwidth dihitung dari counter interface tunnel; timer dari waktu tersambung.

### Browser VPN

Tombol **Buka Browser VPN** tidak memakai OpenVPN. Vipiny membuka tunnel SSH (SOCKS5) ke VPS
dengan SSH key-nya sendiri di port lokal acak, lalu menjalankan Chrome (kalau tidak ada:
Microsoft Edge, lalu Chromium) dengan profil terpisah di `~/.config/vipiny/browser/<server>`:

- `--proxy-server=socks5://127.0.0.1:<port>`: semua halaman lewat VPS.
- `--host-resolver-rules`: DNS tidak pernah di-resolve di laptop, ikut lewat VPS.
- `--disable-quic`: QUIC (UDP) tidak bisa lewat SOCKS, jadi dimatikan.
- Preferensi profil `webrtc.ip_handling_policy = disable_non_proxied_udp`: WebRTC tidak bisa
  membocorkan IP asli. Diatur di profil ini saja, bukan policy, jadi Chrome biasa tidak berubah.

Kalau tunnel putus, Chrome itu tidak bisa membuka apa pun (tidak pernah jatuh ke koneksi
langsung) dan Vipiny menyambungkan tunnel lagi. Tutup Chrome-nya, tunnel ikut ditutup. Profil
(login, cookie) tetap tersimpan sampai VPS-nya dihapus.

<p align="center"><img src="docs/progress.png" width="360" alt="Progres pembuatan VPN"></p>

Menghapus VPS dari Vipiny juga menghapus koneksi NetworkManager dan file lokalnya.
Menutup jendela tidak mematikan aplikasi selama ikon top bar aktif; pilih **Keluar** untuk
benar-benar keluar (koneksi VPN yang sedang jalan tetap aktif di NetworkManager).

## Biaya

VPS ditagih per jam oleh provider sampai dihapus, terlepas dari VPN sedang dipakai atau
tidak. Perkiraan biaya di daftar server dihitung dari harga per jam × lama VPS berjalan.

## Lisensi

MIT
