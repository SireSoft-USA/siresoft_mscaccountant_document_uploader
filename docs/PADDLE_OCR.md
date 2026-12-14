# PaddleOCR for scans (optional)

Scans and photos are read by Tesseract unless PaddleOCR is turned on. PaddleOCR
(PP-OCR, Apache 2.0) usually reads statement tables better: shaded headings, small
decimal points, numbers next to column lines. It runs on the server's CPU. No document
leaves the server: only the model files are downloaded, once, when it is installed.

What it changes: only who reads the scan. Its words go to the same column reader and the
same checks as Tesseract's (`extraction/ocr_layout.py`, `bank_layout.py`). The vision
model, the balance checks and the review page are unchanged.

## Turn it on (Docker)

In `.env.server`:

```
INSTALL_PADDLE=true
INTAKE_OCR_ENGINE=paddle
# INTAKE_PADDLE_OCR_CPU_THREADS=8
INTAKE_OCR_DPI=200
```

Then build and restart. The image grows by about 1.2 GB plus the model files, which are
downloaded during the build (the server needs internet access for that build only).

Check that it loaded: the worker log shows `PaddleOCR loaded` at the first scan. If it
shows `PaddleOCR not available, using Tesseract`, the scan was read by Tesseract as before.

## Turn it on (CentOS, systemd)

In `/etc/msc-intake/intake.env`:

```
INSTALL_PADDLE=true
INTAKE_OCR_ENGINE=paddle
PADDLE_PDX_CACHE_HOME=/var/lib/msc-intake/paddlex
```

Then `sudo deploy/centos/install.sh`. It installs the "paddle" extra and the system
libraries (mesa-libGL, glib2, libgomp), and downloads the model files into
`PADDLE_PDX_CACHE_HOME`. That folder must be writable by the service (the worker runs
with `ProtectSystem=strict`; `/var/lib/msc-intake` is its writable folder).

## Turn it off

Remove `INTAKE_OCR_ENGINE=paddle` (or set it to `tesseract`) and restart. Tesseract
reads scans again; nothing else changes. `INSTALL_PADDLE` can stay: unused, it only
takes disk space.

## Settings

| Setting (env) | Default | Meaning |
|---|---|---|
| `INTAKE_OCR_ENGINE` | `tesseract` | `paddle` to read scans with PaddleOCR |
| `INTAKE_PADDLE_OCR_CPU_THREADS` | 8 | CPU threads per Celery process |
| `INTAKE_PADDLE_OCR_DEVICE` | `cpu` | `gpu` or `gpu:1`: read on the GPU (see above) |
| `INTAKE_SCAN_INPUT` | `image` | `ocr_text`: the model gets the OCR text of a scan, not its page images (below) |
| `INTAKE_PADDLE_OCR_LANG` | `en` | recognition language |
| `INTAKE_PADDLE_OCR_MKLDNN` | false | oneDNN speed-up for Intel CPUs (see below) |
| `INTAKE_OCR_DPI` | 300 | resolution scans are rendered at for OCR (Tesseract and PaddleOCR) |

**Speed.** On a scanned invoice page PaddleOCR took about 52 s at 300 DPI and 25 s at
200 DPI, with the same invoice number and total read. 16 threads instead of 8 made no
difference (it stayed near 9 cores without oneDNN), and oneDNN failed on that build.
Tesseract reads small print better at 300 DPI: lower it only with PaddleOCR.

`PADDLE_OCR_MIN_SCORE` (0.3, in `DOCUMENT_INTAKE`): lines PaddleOCR is less sure of are
left out, as Tesseract leaves out words it could not read.

**CPU use.** Each Celery process (`CELERY_CONCURRENCY`, default 4) loads its own
PaddleOCR (roughly 0.5 to 1 GB of RAM each) and reads one page at a time with
`INTAKE_PADDLE_OCR_CPU_THREADS` threads. 4 processes x 8 threads = 32 cores. On a server
with 88 cores, 16 threads each is worth trying. `INTAKE_OCR_PARALLEL_PAGES` applies to
Tesseract only.

**oneDNN.** Off by default: with some Paddle 3 builds on the CPU it fails with
`ConvertPirAttribute2RuntimeAttribute not support`. Turn it on only after a test scan
works with it; it can make Paddle noticeably faster on Intel CPUs.

## On the GPU (Docker)

PaddleOCR can read on an NVIDIA GPU instead of the CPU. Three things are needed:

1. **The NVIDIA Container Toolkit on the server**, so containers can see the GPU (Rocky
   Linux: NVIDIA's `nvidia-container-toolkit` package, then
   `sudo nvidia-ctk runtime configure --runtime=docker` and `sudo systemctl restart docker`;
   that restart stops every container on the server for a moment). Check:
   `docker run --rm --gpus all nvidia/cuda:11.8.0-base-ubuntu22.04 nvidia-smi`.
2. **Paddle's GPU build in the image**: `PADDLE_GPU=true` next to `INSTALL_PADDLE=true`, then
   `docker compose build`. The default is `paddlepaddle-gpu==3.3.1` (the CPU build's version; 3.0.0 cannot read
   PaddleOCR's current models) built for CUDA 11.8
   (`PADDLE_GPU_PACKAGE`, `PADDLE_GPU_INDEX` build arguments change it). The image grows
   by about 3 GB. This build cannot load without the NVIDIA driver, which a build does not
   have, so its model files are downloaded at the first scan instead (the server needs
   internet access then) and kept in the `paddlex` volume of `docker-compose.gpu.yml`.
   Without that file the worker has no driver either, and scans are read by Tesseract.
   With that file the web image is built without PaddleOCR (it never reads scans), so the
   large GPU build is made once. The build still needs about 40 GB free on the disk that
   holds Docker's data; `docker builder prune -f` afterwards gives most of it back.
3. **The worker sees the GPU** (`docker-compose.gpu.yml`) and PaddleOCR is told to use it:

   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.override.yml:docker-compose.gpu.yml
   INTAKE_PADDLE_OCR_DEVICE=gpu        # or gpu:1 for the second card
   ```

   Leave `docker-compose.override.yml` out of `COMPOSE_FILE` if there is none.

Check: the worker log shows `PaddleOCR loaded` with `"device": "gpu"`, and `nvidia-smi`
lists a python process while a scan is read. When Paddle cannot use the card (a CPU build,
no driver in the container, a card older than the build supports) the log shows
`PaddleOCR cannot use the GPU, using the CPU` or `PaddleOCR failed on the GPU, using the
CPU`, and the scan is read on the CPU as before.

Download the model files once, right after the first start, so the worker processes do
not all fetch them at the same first scan:

```
docker exec msc-intake-worker-1 python manage.py shell -c "from document_intake.extraction import paddle_ocr; paddle_ocr._load(); print(paddle_ocr._device)"
```

GPU memory is taken as needed (`FLAGS_allocator_strategy=auto_growth`), not reserved at
start. Every Celery process loads its own PaddleOCR (`CELERY_CONCURRENCY`), and Ollama uses
the same cards: with 8 GB cards, put PaddleOCR on the card Ollama needs least
(`gpu:1`), or lower `CELERY_CONCURRENCY`.

## When PaddleOCR cannot run

Not installed, a missing system library, model files that cannot be found or a page
it fails on: that document is read by Tesseract instead, and the log says so (error type
only, never document content). Choosing PaddleOCR never stops a document from being read.
After one failure to load, a worker process does not try again until it restarts.

## How it is tested

The tests (`tests/unit/test_paddle_ocr.py`) use a fake engine that answers like
`PaddleOCR.predict` (`rec_texts`, `rec_scores`, `rec_boxes`). Whether PaddleOCR reads a
given bank's scans better than Tesseract can only be seen on the server: compare the
review page of the same scan with `INTAKE_OCR_ENGINE` set to `tesseract` and to `paddle`.

## Sending the OCR text instead of page images

By default the model reads a scan from its page images. With `INTAKE_SCAN_INPUT=ocr_text` it
gets the OCR text of each page instead: invoices and receipts as one text, bank and card
statements page by page, and auto-detect too.

- Faster: a text request needs no image processing, and `OLLAMA_VISION_NUM_GPU=0` only keeps
  image requests on the CPU, so text requests run on the GPU.
- Less sure: the model cannot see the page, so an OCR misreading (8 read as 3, a column out of
  line) reaches the result. The usual checks (totals, balances, OCR amounts) still run.
- A page whose OCR text is shorter than `MIN_TEXT_CHARS_PER_PAGE` (40), or a scan OCR did not
  read, is still sent as an image. Digital PDFs are not affected.
- The worker logs `scan sent as OCR text` with the page count (never the text).

Compare a few real scans with both settings before keeping `ocr_text`. After changing it,
`sudo systemctl restart msc-intake`, then Reprocess.

A file split into parts is read by OCR once: each part keeps the OCR text of its own pages
and is not read again.

### Check that the GPU really reads

On a Quadro M5000 (Maxwell, 2015) PaddleOCR loaded on the GPU and ran without any error,
but found no text at all (the same page on the CPU: 168 lines). The OCR text was then
empty, so every scan went to the model as images. After switching to the GPU, read one
real page with `paddle_ocr._create("gpu")` and `paddle_ocr._create("cpu")` (`predict`) and
compare the number of `rec_texts`; the worker log of a scan should also show
`scan sent as OCR text` when `INTAKE_SCAN_INPUT=ocr_text`.

If the GPU finds nothing, set `INTAKE_PADDLE_OCR_DEVICE=cpu`: the model still runs on the
GPU with `INTAKE_SCAN_INPUT=ocr_text`.
