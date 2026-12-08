# Instabox Auto-Resume V2

Auto-resume **dari luar mesin** untuk Instabox Free: watchdog Python yang
jalan di GitHub Actions (GitHub-hosted runner `ubuntu-latest`, tiap 5
menit) dan membangunkan kembali mesin `tanysz` setelah platform
auto-pause — hanya bila masih ada pekerjaan yang perlu diteruskan.

Scheduler TIDAK jalan di dalam box: saat box pause, cron/systemd di
dalamnya ikut berhenti. Semua rahasia tinggal di GitHub Secrets.

## Cara kerja

Setiap 5 menit watchdog melakukan `GET /v1/machines/{id}` (read-only,
tidak membangunkan mesin) lalu memutuskan:

| State mesin | Keputusan |
|---|---|
| `running` | Tidak ada aksi |
| `starting` / `resuming` / `pausing` / `stopping` / `creating` | Tunggu, jangan kirim operasi paralel |
| `paused`, auto-suspend (`autoSuspendedAt` terisi), cooldown habis | `POST /v1/machines/{id}/wake` |
| `paused`, masih dalam cooldown (`cooldownUntil` di masa depan) | Tunggu, jangan wake/resume |
| `paused` manual (`autoSuspendedAt` kosong) | Tetap pause (default) |
| `stopped` | Tetap stop (default) |
| `deleted` / `failed` / state tak dikenal | Laporkan, perlu intervensi — jangan buat box baru, jangan force restart |

Setelah aksi, watchdog mengikuti operation sampai `succeeded`/`failed`
lalu membaca ulang state mesin. **Tidak pernah mengklaim "running" hanya
dari HTTP 202.**

### Wake vs resume — diverifikasi dari dokumen resmi

- Mesin yang pause **sendiri** (idle / max-run) dikenali dari field
  `autoSuspendedAt` yang terisi. Ia dibangunkan dengan
  `POST /v1/machines/{id}/wake` (sama seperti yang dikirim tab Computer /
  Files di dashboard, dan perintah `instabox wake`).
- Mesin yang di-pause **manual** tetap offline sampai di-resume dengan
  `POST /v1/machines/{id}/resume`. Watchdog hanya melakukannya bila
  `INSTABOX_ALLOW_RESUME_MANUAL=true` (opt-in eksplisit, default off).
- Mesin `stopped` hanya di-start (`POST .../start`) bila
  `INSTABOX_ALLOW_START_STOPPED=true` (default off).
- Semua lifecycle mutation memakai header `Idempotency-Key` (wajib
  menurut `llms.txt`).
- Satu ketidakpastian yang jujur: dokumen tidak menyatakan eksplisit
  apakah wake pasca-cooldown max-run harus memakai `wake` atau `resume`.
  Watchdog memakai `wake` (jalur self-pause yang terdokumentasi) dan
  mencatat kode respons API apa adanya bila ditolak; uji wake nyata
  belum dilakukan karena box sedang `running` (lihat "Status saat ini").

### Error handling

- `409 machine_cooldown` → hormati `Retry-After` / `retryAfterSeconds` /
  `cooldownUntil`, tidak ada retry dalam run yang sama.
- `409 operation_conflict` → operasi lain sedang jalan, tidak ada aksi.
- `409 max_run_disabled` → perlu intervensi (maxRunMinutes = 0).
- `429` → hormati `Retry-After`, tanpa retry agresif; run terjadwal
  berikutnya (5 menit) mencoba lagi.
- `401` / `403` → masalah secret/scope, perlu perbaikan manual.
- `5xx` / network error → transient, coba lagi di run berikutnya.

## Kill switch: WORK_PENDING

Satu variabel mematikan seluruh sistem: bila `INSTABOX_WORK_PENDING`
bukan `true`, watchdog **tidak memanggil API sama sekali** (bahkan GET
pun tidak). `INSTABOX_AUTO_RESUME=false` melakukan hal yang sama.

- `WORK_PENDING=true` = ada pekerjaan yang memang perlu diteruskan
  (job runner masih pending / render belum selesai). Nyalakan saat
  mengantre pekerjaan, matikan setelah selesai.
- Jangan biarkan `true` selamanya: itu sama saja ping palsu 24/7, yang
  dilarang instruksi.

## Integrasi dengan runner /data/myapp

Audit 2026-12-09 00:31 WIB: runner utuh di `/data/myapp` (systemd service
`myapp`, SQLite WAL `state/jobs.sqlite3`, checkpoint atomik, job ID
idempotent). Status saat audit: service `inactive` (idle-exit sesuai
desain), 0 job pending — hanya job uji `live-1` (`done`, 600/600 unit,
hasil terverifikasi).

- **Tidak ada duplikasi job saat resume.** Auto-pause biasa menjaga
  memori/proses, jadi worker yang sedang jalan tetap ada setelah wake.
  Bila mesin sempat stop/reboot, service autostart (`enabled`) dan worker
  lanjut dari checkpoint di `/data` — job yang sudah `done` tidak
  diulang. Watchdog sendiri tidak pernah me-restart job atau me-requeue
  apa pun; ia hanya memverifikasi mesin kembali `running`.
- **WORK_PENDING tidak bisa dibaca watchdog dari box saat pause.**
  Membaca file/state box lewat API (`GET /v1/machines/{id}/files/...`)
  justru membangunkan mesin yang self-pause — jadi penanda pekerjaan
  sengaja tinggal di GitHub Variables dan diatur oleh yang mengantre
  pekerjaan. Cara praktis: set `INSTABOX_WORK_PENDING=true` saat enqueue
  job (mis. setelah `bash scripts/enqueue.sh ...`), dan set `false`
  setelah `status` menunjukkan semua job `done`.
- **Activity lease resmi** (`PUT /v1/machines/{id}/activity-leases/{taskID}`,
  `ttlSeconds` 30–3600, lepas dengan `DELETE` setelah job selesai)
  dipertimbangkan hanya untuk job aktif yang terlihat idle saat menunggu
  I/O. Lease TIDAK memperpanjang max-run dan TIDAK diotomatisasi di
  watchdog ini — pemakaiannya manual selama job berjalan, karena lease
  yang kelupaan menahan mesin tetap nyala tanpa pekerjaan nyata.

## Pemasangan (untuk Tanysz)

### 1. Repo sudah berisi file-file ini

```
watchdog.py                              # watchdog (stdlib only)
.github/workflows/instabox-auto-resume.yml
tests/test_watchdog.py                   # 28 unit test
README.md
```

### 2. Isi GitHub Secrets (Tany TIDAK bisa mengisi ini)

Buka repo di GitHub → **Settings → Secrets and variables → Actions →
Secrets → New repository secret**:

| Secret | Isi |
|---|---|
| `INSTABOX_API_KEY` | API key Instabox (`ibk_...`), scope `machines:read` + `machines:write` (tanpa delete). Buat di dashboard Instabox → API keys bila belum ada. |
| `INSTABOX_MACHINE_ID` | `m_agrfnecklxepnym2clrmgoxhde` |

### 3. Isi GitHub Variables (halaman yang sama → Variables)

| Variable | Nilai |
|---|---|
| `INSTABOX_AUTO_RESUME` | `true` (master enable) |
| `INSTABOX_WORK_PENDING` | `true` hanya saat ada pekerjaan pending; `false` bila tidak ada |

Opsional (biarkan kosong kecuali Tanysz memang mau):

| Variable | Nilai |
|---|---|
| `INSTABOX_ALLOW_RESUME_MANUAL` | `true` = auto-resume juga mesin yang di-pause manual |
| `INSTABOX_ALLOW_START_STOPPED` | `true` = auto-start mesin yang di-stop |

### 4. Uji manual

GitHub repo → **Actions → Instabox Auto-Resume → Run workflow**.
Periksa log: baris `machine_state` + `decision` menunjukkan apa yang
terjadi. Bila secret belum diisi, run gagal dengan pesan yang jelas
(`INSTABOX_API_KEY secret is not set`).

## Uji lokal

```bash
# Unit test (tanpa API key, tanpa network)
python3 -m unittest discover -s tests -v

# Dry-run simulasi (tanpa API key, tanpa network)
INSTABOX_WORK_PENDING=true INSTABOX_MACHINE_ID=m_xxx python3 watchdog.py --dry-run --simulate-state=paused:auto
INSTABOX_WORK_PENDING=true INSTABOX_MACHINE_ID=m_xxx python3 watchdog.py --dry-run --simulate-state=paused:cooldown:900
INSTABOX_WORK_PENDING=true INSTABOX_MACHINE_ID=m_xxx python3 watchdog.py --dry-run --simulate-state=paused:manual

# Cek baca-saja terhadap mesin nyata (tidak ada mutasi)
INSTABOX_API_KEY=... INSTABOX_MACHINE_ID=m_xxx python3 watchdog.py --check-only
```

## Hasil uji (2026-12-09 ~00:31 WIB)

- **Unit test: 28/28 lolos.** Semua 10 skenario §5 ter-cover: running→no-op;
  paused idle→wake saat WORK_PENDING=true; paused cooldown→tidak ada wake;
  cooldown selesai→wake; paused manual→tetap pause (dan resume hanya
  dengan opt-in); stopped→tetap stop (dan start hanya dengan opt-in);
  409/429/401/403→tindakan benar tanpa spam; tidak ada eksekusi ganda
  (state transisional→tunggu, tepat 1 wake per run, operasi gagal→tidak
  ada wake kedua); boot dari checkpoint (watchdog hanya verifikasi
  `running`, tidak me-restart job); kill switch→nol panggilan API.
  Satu bug ketemu saat pengujian dan sudah diperbaiki: `env_bool` sempat
  membaca `os.environ` alih-alih env yang di-pass (20 test gagal sebelum
  perbaikan, 28/28 setelahnya).
- **Dry-run CLI (tanpa API key):** running→noop; paused:auto→wake lalu
  `verified_running`; paused:manual→noop; paused:cooldown:900→
  `wait_cooldown`; stopped→noop; deleted→`needs_intervention` (exit 2);
  resuming→`wait_transitional`; WORK_PENDING=false→`disabled_no_api_call`
  tanpa panggilan apa pun.
- **Validasi API nyata (baca-saja):** watchdog membaca mesin live
  `m_agrfnecklxepnym2clrmgoxhde` lewat helper vault (kunci tidak pernah
  dibaca/ditampilkan): state `running`, `cooldownUntil: null`,
  `autoSuspendedAt` tidak ada → keputusan `noop`, exit 0. Field aktual
  cocok dengan asumsi watchdog.
- **Workflow YAML** ter-parse valid; schedule `*/5 * * * *` +
  `workflow_dispatch`, runner `ubuntu-latest`, 4 steps.

## Status saat ini — baca dengan jujur

- File lengkap dan teruji di `~/workspace/projects/instabox-auto-resume-v2/`.
- **Repo GitHub `HelloTan/instabox-auto-resume-v2` BELUM dibuat/dorong.**
  Pembuatan repo kosong butuh browser (login GitHub Tanysz); push file
  teks dilakukan setelahnya via `github push-files`. Langkah ini menunggu
  parent agent / Tanysz.
- **GitHub Secrets BELUM diisi.** Workflow tidak akan aktif sampai Tanysz
  memasukkan `INSTABOX_API_KEY` + `INSTABOX_MACHINE_ID` sendiri (langkah
  di atas). Tany tidak bisa mengisi secret ini.
- **Uji wake nyata BELUM dilakukan.** Box sedang `running`; memaksa pause
  untuk menguji wake dilarang instruksi. Wake nyata hanya bisa dibuktikan
  saat box benar-benar pause sendiri di lain waktu.
- **Auto-resume BELUM aktif** sampai repo + secrets + variables di atas
  selesai.

## Batasan tegas

- Bukan 24/7: saat cooldown max-run (5–20 / 60–75 / 120–135 menit),
  mesin TIDAK bisa dibangunkan — watchdog menunggu `cooldownUntil`.
- Scheduler GitHub tidak real-time dan bisa delay beberapa menit.
- Pause/stop manual tetap butuh resume manual kecuali opt-in diaktifkan.
- Tidak mengakali idle limit, max-run, cooldown, lock keamanan, akun,
  atau kuota. Tidak ada fake keep-alive di mana pun.
- Perubahan paket berbayar butuh persetujuan Tanysz.

## Referensi

- https://instabox.sh/docs/machines/lifecycle
- https://instabox.sh/docs/machines/auto-pause
- https://instabox.sh/docs/security/api-keys
- https://instabox.sh/llms.txt
- Instruksi V1: `~/workspace/user/files/INSTRUKSI_MUSE_AI_INSTABOX.md`
  (runner/checkpoint di `/data/myapp`)
