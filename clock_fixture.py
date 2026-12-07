import json
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.support import LocalGallery, RejectedRequest, gallery_input, open_gallery, panel_operation


@contextmanager
def venue_unavailable(gallery):
    """Temporarily hide the venue database of a disposable LocalGallery."""
    venue = Path(gallery.database)
    with TemporaryDirectory(dir=venue.parent) as directory:
        held = Path(directory) / venue.name
        venue.rename(held)
        try:
            venue.mkdir()
            try:
                yield
            finally:
                venue.rmdir()
        finally:
            held.rename(venue)


def main():
    with TemporaryDirectory() as directory, LocalGallery(Path(directory) / "gallery.sqlite3") as gallery:
        client = gallery.client
        session = open_gallery(client, gallery_input("atlas"))["session_id"]
        client.post("tick", session_id=session, tick=1)
        press_args = {"session_id": session, "board_id": "L", "tick": 1, "request_id": "left"}
        press = gallery.lose_reply("touch", **press_args)
        empty = panel_operation(client, "seal", session, "R", 1, "right-empty")
        with venue_unavailable(gallery):
            try:
                client.get("session", session_id=session)
            except RejectedRequest as error:
                assert error.status == 503, error
            else:
                raise AssertionError("The venue database remained reachable")
            assert client.get("receipt", session_id=session, request_id="left") == press
            held = client.get("delivery", delivery_id=press["delivery_id"])
        gallery.restart()
        client = gallery.client
        assert client.post("touch", **press_args) == press
        client.deliver(empty)
        assert client.get("inspect", session_id=session, group_id="atlas", tick=1)["status"] == "pending"
        client.post("receive", evidence=held)
        closed = client.post("close", session_id=session)
        report = client.post("report", session_id=session)
        assert closed["last_tick"] == report["last_tick"] == 1
        assert report["status"] == "published", report
        entry, = report["entries"]
        assert entry["clip"]["audio_id"] == "ridge", entry
        assert [item["event_id"] for item in entry["sources"]] == [press["delivery_id"]], entry
        assert client.post("report", report_id=report["report_id"]) == report
        print(json.dumps({"receipt": press, "report": report}, ensure_ascii=False))


if __name__ == "__main__":
    main()
