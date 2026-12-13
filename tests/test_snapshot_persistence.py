import io
import json
import subprocess
import zipfile

from gh_analyzer import snapshot
from gh_analyzer.model_client import Usage
from gh_analyzer.object_storage import SnapshotStore
from gh_analyzer.service import AnalyzerService


def test_requested_sha_wins_if_repository_advances(tmp_path, tmp_repo, monkeypatch):
    repo = tmp_repo([
        {"files": {"main.py": "version = 1\n"}},
        {"files": {"main.py": "version = 2\n"}},
    ])
    wanted = snapshot.git(repo, "rev-parse", "HEAD~1").strip()

    def clone(_repo, destination, _depth):
        subprocess.run(["git", "clone", "-q", repo.as_uri(), str(destination)], check=True)

    monkeypatch.setattr(snapshot, "_clone", clone)
    pinned = snapshot.snapshot("owner/repo", str(tmp_path / "pinned"), expected_sha=wanted)
    assert pinned.sha == wanted
    assert (pinned.root / "main.py").read_text().strip() == "version = 1"


def test_remote_snapshot_and_summary_survive_service_restart(tmp_path, tmp_repo):
    repo = tmp_repo([{"files": {"main.py": "def main():\n    return 1\n", ".env": "TOKEN=private\n"}}])
    snap = snapshot.snapshot(str(repo))
    snap.source = "github"

    class Bucket:
        objects = {}

        def put_object(self, **request):
            key = request["Key"]
            assert request["IfNoneMatch"] == "*" and key not in self.objects
            self.objects[key] = request["Body"].read()

        def delete_object(self, **request):
            del self.objects[request["Key"]]

    class Model:
        def chat(self, messages, **_):
            assert "main.py" in messages[1]["content"]
            assert "return 1" not in messages[1]["content"]
            return {"content": "The Python entry point is main.py."}, Usage()

    bucket = Bucket()
    objects = SnapshotStore(bucket, "test-bucket")
    data = tmp_path / "data"
    service = AnalyzerService(data, sync=True, snapshotter=lambda *_: snap, objects=objects, summary_client=Model())
    record = service.submit("student", "owner/repo")
    assert record.status == "ready" and record.object_key
    with zipfile.ZipFile(io.BytesIO(bucket.objects[record.object_key])) as archive:
        assert set(archive.namelist()) == {"snapshot.json", "tree/main.py"}
        assert json.loads(archive.read("snapshot.json"))["sha"] == snap.sha

    restarted = AnalyzerService(data, sync=True, objects=objects)
    restored = restarted.get(record.id, "student")
    assert restarted.student_view(restored)["understanding"]["architecture_summary"] == "The Python entry point is main.py."
    restarted.delete(restored)
    assert not bucket.objects
    assert not AnalyzerService(data, sync=True).mine("student")
