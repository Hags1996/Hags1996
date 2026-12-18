"""Branch isolation in the REST API: a branch_id from the request must be the user's own
branch, unless the role is network-wide. All data here is invented."""
import asyncio

import pytest

import db
from conftest import ADMIN_ID
from test_api import api_client, auth_headers  # noqa: F401  (api_client is a fixture)

WORKER_A = 1001
MANAGER_A = 1002
BRANCH_ADMIN_A = 1003
NETWORK_IDS = {
    db.ROLE_HR: 1004,
    db.ROLE_OPS_DIRECTOR: 1005,
    db.ROLE_OWNER: 1006,
}
SECRET_B = "Branch B only note"
SECRET_A = "Branch A only note"


@pytest.fixture
def branches(api_client):  # noqa: F811
    """Two invented branches, one user per role, one knowledge item per branch."""

    async def seed():
        a_id = await db.create_branch("Branch A")
        b_id = await db.create_branch("Branch B")
        await db.add_user(WORKER_A, "Test User", "Branch A", "Barista", db.ROLE_WORKER, db.USER_ACTIVE)
        await db.add_user(MANAGER_A, "Test Manager", "Branch A", "Manager", db.ROLE_MANAGER, db.USER_ACTIVE)
        await db.add_user(BRANCH_ADMIN_A, "Test Admin", "Branch A", "Head", db.ROLE_BRANCH_ADMIN, db.USER_ACTIVE)
        for role, uid in NETWORK_IDS.items():
            await db.add_user(uid, f"Test {role}", db.NO_BRANCH, "Office", role, db.USER_ACTIVE)
        return a_id, b_id

    a_id, b_id = asyncio.run(seed())
    admin_hdrs = auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN)
    for bid, title in ((a_id, SECRET_A), (b_id, SECRET_B)):
        resp = api_client.post(
            "/api/v1/knowledge",
            headers=admin_hdrs,
            json={"category": "processes", "title": title, "content": f"{title} text", "branch_id": bid},
        )
        assert resp.status_code == 201
    return a_id, b_id


def _titles(resp) -> set[str]:
    return {item["title"] for item in resp.json()["items"]}


# --- GET /api/v1/knowledge?branch_id= ---

def test_knowledge_own_branch_ok(api_client, branches):  # noqa: F811
    a_id, _ = branches
    hdrs = auth_headers(WORKER_A, db.ROLE_WORKER)

    default = api_client.get("/api/v1/knowledge", headers=hdrs)
    assert default.status_code == 200
    assert SECRET_A in _titles(default) and SECRET_B not in _titles(default)

    own = api_client.get(f"/api/v1/knowledge?branch_id={a_id}", headers=hdrs)
    assert own.status_code == 200
    assert SECRET_A in _titles(own) and SECRET_B not in _titles(own)


@pytest.mark.parametrize(
    "uid, role",
    [(WORKER_A, db.ROLE_WORKER), (MANAGER_A, db.ROLE_MANAGER), (BRANCH_ADMIN_A, db.ROLE_BRANCH_ADMIN)],
)
def test_knowledge_other_branch_forbidden(api_client, branches, uid, role):  # noqa: F811
    _, b_id = branches
    resp = api_client.get(f"/api/v1/knowledge?branch_id={b_id}", headers=auth_headers(uid, role))
    assert resp.status_code == 403
    assert SECRET_B not in resp.text


@pytest.mark.parametrize("role", [db.ROLE_HR, db.ROLE_OPS_DIRECTOR, db.ROLE_OWNER])
def test_knowledge_other_branch_network_role_ok(api_client, branches, role):  # noqa: F811
    _, b_id = branches
    resp = api_client.get(f"/api/v1/knowledge?branch_id={b_id}", headers=auth_headers(NETWORK_IDS[role], role))
    assert resp.status_code == 200
    assert SECRET_B in _titles(resp) and SECRET_A not in _titles(resp)


def test_knowledge_other_branch_superadmin_ok(api_client, branches):  # noqa: F811
    _, b_id = branches
    resp = api_client.get(f"/api/v1/knowledge?branch_id={b_id}", headers=auth_headers(ADMIN_ID, db.ROLE_SUPERADMIN))
    assert resp.status_code == 200
    assert SECRET_B in _titles(resp)


# --- POST /api/v1/assistant/ask {branch_id} ---

def _ask(api_client, hdrs, branch_id=None):  # noqa: F811
    body = {"question": "Branch only note"}
    if branch_id is not None:
        body["branch_id"] = branch_id
    return api_client.post("/api/v1/assistant/ask", headers=hdrs, json=body)


def test_assistant_own_branch_ok(api_client, branches):  # noqa: F811
    a_id, _ = branches
    hdrs = auth_headers(WORKER_A, db.ROLE_WORKER)

    default = _ask(api_client, hdrs)
    assert default.status_code == 200
    assert SECRET_B not in default.json()["answer"]

    own = _ask(api_client, hdrs, a_id)
    assert own.status_code == 200
    assert SECRET_A in own.json()["answer"]


@pytest.mark.parametrize(
    "uid, role",
    [(WORKER_A, db.ROLE_WORKER), (MANAGER_A, db.ROLE_MANAGER), (BRANCH_ADMIN_A, db.ROLE_BRANCH_ADMIN)],
)
def test_assistant_other_branch_forbidden(api_client, branches, uid, role):  # noqa: F811
    _, b_id = branches
    resp = _ask(api_client, auth_headers(uid, role), b_id)
    assert resp.status_code == 403
    assert SECRET_B not in resp.text


@pytest.mark.parametrize("role", [db.ROLE_HR, db.ROLE_OPS_DIRECTOR, db.ROLE_OWNER])
def test_assistant_other_branch_network_role_ok(api_client, branches, role):  # noqa: F811
    _, b_id = branches
    resp = _ask(api_client, auth_headers(NETWORK_IDS[role], role), b_id)
    assert resp.status_code == 200
    assert SECRET_B in resp.json()["answer"]
