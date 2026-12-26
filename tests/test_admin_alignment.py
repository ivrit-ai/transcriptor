import base64
import json

import httpx
from pydantic import SecretStr

from app.config import settings
from app.models.line import Line
from app.models.page import Page
from app.models.transcription import Transcription
from app.services import alignment

from .conftest import make_batch, make_line, make_page, make_transcription


def test_curator_alignment_is_a_read_only_rotated_suggestion(
    client, db_session, consented_user, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(settings, "admin_emails", [])
    monkeypatch.setattr(settings, "local_data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "images_serve_origin", "")
    monkeypatch.setattr(settings, "orli_align_api_url", "https://align.example/")
    monkeypatch.setattr(settings, "orli_api_key", SecretStr("test-key"))
    image_bytes = b"original page image"
    (tmp_path / "p1.jpg").write_bytes(image_bytes)
    page = make_page(db_session, make_batch(db_session), w=800, h=1200)
    page.image_rotation = 180
    line = make_line(db_session, page)
    transcription = make_transcription(db_session, line, consented_user)
    page_id, line_id, transcription_id = page.id, line.id, transcription.id
    polygon = [[900, 10], [1100, 10], [1100, 40], [900, 40]]

    def upstream(request):
        assert request.method == "POST"
        assert request.url == httpx.URL("https://align.example/v1/cutouts")
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {
            "image_base64": base64.b64encode(image_bytes).decode("ascii"),
            "include_crops": False,
            "apply_exif": True,
        }
        return httpx.Response(200, json={
            "schemaVersion": "line-cutouts/1.0",
            "rot_cw_deg": 90,
            "image_size": [1200, 800],
            "lines": [{"polygon_px": polygon}],
        })

    create_client = httpx.Client
    monkeypatch.setattr(
        alignment.httpx, "Client",
        lambda **kwargs: create_client(transport=httpx.MockTransport(upstream), **kwargs),
    )
    url = f"/api/admin/page_lines/suggest_alignment?page_id={page_id}"
    assert client.post(url).status_code == 403

    consented_user.role = "curator"
    db_session.flush()
    response = client.post(url)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "rotation": 90,
        "lines": [{"bbox": {"x": 900, "y": 10, "w": 200, "h": 30}, "polygon": polygon}],
    }
    db_session.expire_all()
    assert db_session.get(Page, page_id).image_rotation == 180
    assert db_session.get(Line, line_id) is not None
    assert db_session.get(Transcription, transcription_id) is not None
