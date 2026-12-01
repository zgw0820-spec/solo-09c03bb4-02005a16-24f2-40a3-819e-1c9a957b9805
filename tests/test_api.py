import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.main import trainer
from app.trainer import TrainerConfig


@pytest.fixture()
def client():
    # Reset state before each test so the module-level trainer is isolated.
    from app import main as main_module

    main_module.trainer = type(trainer)(
        TrainerConfig(n_batches=6, learning_rate=0.1)
    )
    from app.main import app

    return TestClient(app)


def test_health_and_config(client):
    assert client.get("/health").json() == {"status": "ok"}
    cfg = client.get("/config").json()
    assert cfg["max_staleness"] == 1
    assert cfg["max_recompute_allowance"] == 1


def test_dataset_info(client):
    info = client.get("/dataset/info").json()
    assert info["n_batches"] == 6
    assert len(info["last_window"]) == 3


def test_claim_submit_flow(client):
    c = client.post(
        "/claim", json={"worker_id": "w1", "batch_id": "batch-000"}
    ).json()
    assert c["status"] == "claimed"
    r = client.post(
        "/submit", json={"worker_id": "w1", "job_id": c["job_id"]}
    ).json()
    assert r["status"] == "applied"
    model = client.get("/model").json()
    assert model["version"] == 1
    detail = client.get("/batches/batch-000").json()
    assert detail["computed_version"] == 0
    assert detail["update_step"] == 1


def test_delay_causes_recompute_via_sleep(client):
    # A claims with a large delay; B applies several quick updates meanwhile.
    a = client.post(
        "/claim",
        json={"worker_id": "wA", "batch_id": "batch-000", "delay_ms": 150},
    ).json()
    assert a["status"] == "claimed"
    for bid in ("batch-001", "batch-002"):
        c = client.post(
            "/claim", json={"worker_id": "wB", "batch_id": bid}
        ).json()
        client.post("/submit", json={"worker_id": "wB", "job_id": c["job_id"]})
    r = client.post(
        "/submit", json={"worker_id": "wA", "job_id": a["job_id"]}
    ).json()
    assert r["status"] == "recompute_required"
    assert r["stale_steps"] == 2
    rec = client.get("/recompute").json()
    assert rec["active"]["batch_id"] == "batch-000"


def test_delay_config_endpoint_applies(client):
    client.post("/batches/batch-003/delay", json={"delay_ms": 0})
    delays = client.get("/delays").json()["delays"]
    assert delays["batch-003"] == 0


def test_predict_uses_model(client):
    c = client.post(
        "/claim", json={"worker_id": "w", "batch_id": "batch-000"}
    ).json()
    client.post("/submit", json={"worker_id": "w", "job_id": c["job_id"]})
    p = client.post("/predict", json={}).json()
    assert p["source"] == "latest_window"
    assert isinstance(p["prediction"], float)
    p2 = client.post("/predict", json={"window": [1.0, 1.0, 1.0]}).json()
    assert p2["source"] == "request"


def test_unknown_batch_returns_404(client):
    resp = client.post(
        "/claim", json={"worker_id": "w", "batch_id": "nope"}
    )
    assert resp.status_code == 404


def test_resubmit_returns_original_step(client):
    c = client.post(
        "/claim", json={"worker_id": "w", "batch_id": "batch-000"}
    ).json()
    first = client.post(
        "/submit", json={"worker_id": "w", "job_id": c["job_id"]}
    ).json()
    second = client.post(
        "/submit", json={"worker_id": "w", "job_id": c["job_id"]}
    ).json()
    assert second["status"] == "already_applied"
    assert second["update_step"] == first["update_step"]
    assert second["repeated"] is True


def test_submit_pre_reset_job_returns_404(client):
    c = client.post(
        "/claim", json={"worker_id": "w", "batch_id": "batch-000"}
    ).json()
    assert c["status"] == "claimed"
    client.post("/admin/reset")
    resp = client.post("/submit", json={"worker_id": "w", "job_id": c["job_id"]})
    assert resp.status_code == 404
    assert resp.json()["detail"]["reason"] == "unknown_job"


def test_claim_completing_after_reset_is_voided(client):
    # A slow claim computes in a worker thread while the main thread resets.
    box = {}

    def slow_claim():
        box["claim"] = client.post(
            "/claim",
            json={"worker_id": "wA", "batch_id": "batch-000", "delay_ms": 400},
        ).json()

    t = threading.Thread(target=slow_claim)
    t.start()
    # Wait until the claim has actually reserved the batch, then reset.
    deadline = time.time() + 5
    while time.time() < deadline:
        if client.get("/batches/batch-000").json()["pending_job_id"]:
            break
        time.sleep(0.02)
    else:  # pragma: no cover - defensive
        raise AssertionError("slow claim never reserved the batch")
    client.post("/admin/reset")
    t.join(timeout=5)

    claim = box["claim"]
    assert claim["status"] == "superseded"
    assert claim["reason"] == "training_reset"
    assert claim["lease_active"] is False
    assert claim["pending_expires_in_ms"] is None
    # The old job id is unknown to the new round.
    resp = client.post(
        "/submit", json={"worker_id": "wA", "job_id": claim["job_id"]}
    )
    assert resp.status_code == 404
    # The new round's batch history is empty.
    assert client.get("/batches/batch-000").json()["index"] == []
    # The new round accepts fresh claims.
    c = client.post(
        "/claim", json={"worker_id": "wB", "batch_id": "batch-000"}
    ).json()
    assert c["status"] == "claimed"
    r = client.post(
        "/submit", json={"worker_id": "wB", "job_id": c["job_id"]}
    ).json()
    assert r["status"] == "applied"


def test_slow_claim_reports_superseded_after_lease_expiry(client):
    # Lease is 5s by default; override it via a fresh trainer for this test.
    from app import main as main_module

    main_module.trainer = type(trainer)(
        TrainerConfig(n_batches=6, learning_rate=0.1, claim_lease_ms=300)
    )
    box = {}

    def slow_claim():
        box["claim"] = client.post(
            "/claim",
            json={"worker_id": "wA", "batch_id": "batch-000", "delay_ms": 600},
        ).json()

    t = threading.Thread(target=slow_claim)
    t.start()
    deadline = time.time() + 5
    while time.time() < deadline:
        if client.get("/batches/batch-000").json()["pending_job_id"]:
            break
        time.sleep(0.02)
    blocked = client.post(
        "/claim", json={"worker_id": "wB", "batch_id": "batch-000"}
    ).json()
    assert blocked["status"] == "already_pending"
    time.sleep(0.4)  # let the 300 ms lease lapse during the compute
    take = client.post(
        "/claim", json={"worker_id": "wB", "batch_id": "batch-000"}
    ).json()
    assert take["status"] == "claimed"
    t.join(timeout=5)

    old = box["claim"]
    assert old["status"] == "superseded"
    assert old["reason"] == "batch_taken_over"
    assert old["pending_expires_in_ms"] is None
    r = client.post(
        "/submit", json={"worker_id": "wA", "job_id": old["job_id"]}
    ).json()
    assert r["status"] == "superseded"
    applied = client.post(
        "/submit", json={"worker_id": "wB", "job_id": take["job_id"]}
    ).json()
    assert applied["status"] == "applied"
    detail = client.get("/batches/batch-000").json()
    by_id = {j["job_id"]: j["status"] for j in detail["index"]}
    assert by_id[old["job_id"]] == "superseded"
    assert by_id[take["job_id"]] == "applied"
