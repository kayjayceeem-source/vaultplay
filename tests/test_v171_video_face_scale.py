"""Video face samples keep enough resolution for YuNet, which caps detection at 1280."""

from pathlib import Path

from PIL import Image

from app.ai_search import VFACE_FRAME_MAX_WIDTH
from app.face_engine import OnnxFaceBackend


def test_video_face_sample_width_keeps_small_face_detectable() -> None:
    assert VFACE_FRAME_MAX_WIDTH >= 1280
    models = Path("/workspace/keepplay-v131-models")
    if not (models / "yunet.onnx").is_file():
        models = Path(__file__).resolve().parents[1] / "models"
    engine = OnnxFaceBackend(models)
    assert engine.available

    face = Image.open(Path(__file__).parent / "fixtures" / "face.jpg").convert("RGB")
    canvas = Image.new("RGB", (1920, 1080), (30, 30, 30))
    canvas.paste(face.resize((140, 140)), (800, 300))

    small = canvas.resize((960, 540), Image.Resampling.BILINEAR)
    kept = canvas.resize((VFACE_FRAME_MAX_WIDTH, round(1080 * VFACE_FRAME_MAX_WIDTH / 1920)), Image.Resampling.BILINEAR)
    assert engine.detect_and_embed(small) == []
    assert len(engine.detect_and_embed(kept)) >= 1
