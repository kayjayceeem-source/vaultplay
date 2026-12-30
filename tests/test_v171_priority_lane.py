"""v1.7.1: interactive work starts before queued background work."""

import threading
import time

from app.adaptive_controller import CONTROLLER, AdjustableSlots


def test_every_background_job_type_is_registered():
    expected = {
        "ingest", "thumbnail", "preview", "proxy", "preview_hd", "filmstrip",
        "waveform", "keyframe", "ocr", "embedding", "face", "video", "edit",
        "studio", "download",
    }
    assert expected <= set(CONTROLLER.gates)


def test_interactive_job_starts_before_waiting_background_jobs():
    gate = AdjustableSlots(1)
    gate.acquire()  # backfill occupies the only slot
    order = []
    started_bg = threading.Event()
    started_ui = threading.Event()

    def background():
        started_bg.set()
        gate.acquire(interactive=False)
        order.append("background")
        gate.release()

    def interactive():
        started_ui.set()
        gate.acquire(interactive=True)
        order.append("interactive")
        gate.release()

    bg = threading.Thread(target=background)
    bg.start()
    assert started_bg.wait(1)
    deadline = time.monotonic() + 1
    while gate.depth < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    ui = threading.Thread(target=interactive)
    ui.start()
    assert started_ui.wait(1)
    deadline = time.monotonic() + 1
    while gate._interactive_waiting < 1 and time.monotonic() < deadline:
        time.sleep(0.005)
    t0 = time.perf_counter()
    gate.release()  # backfill finishes
    ui.join(2)
    bg.join(2)
    waited_ms = (time.perf_counter() - t0) * 1000
    assert order[0] == "interactive", order
    assert waited_ms < 500, waited_ms
