"""Exercise a fresh browser session using the packaged node, proxy and Chromium."""

import asyncio
import os
import socket
from contextlib import closing
from uuid import UUID, uuid4

import docker
import httpx
from websockets.asyncio.client import connect

HOST = "cloud-browser-node:8795"
SESSION_LABEL = "dev.agentplatform.cloud-browser.session"
KIND_LABEL = "dev.agentplatform.cloud-browser.kind"
NODE_ID_HEADER = "X-Cloud-Browser-Node-ID"


def assert_container_isolation(session_id: str) -> None:
    with closing(docker.from_env(timeout=10)) as docker_client:
        node = docker_client.containers.get(socket.gethostname())
        children = {
            container.labels[KIND_LABEL]: container
            for container in docker_client.containers.list(
                filters={"label": f"{SESSION_LABEL}={session_id}"}
            )
        }
        assert children.keys() == {"worker", "proxy"}
        assert any(m["Destination"] == "/var/run/docker.sock" for m in node.attrs["Mounts"])
        for child in children.values():
            child.reload()
            assert child.attrs["Image"] == node.attrs["Image"]
            assert child.attrs["Config"]["User"] == "10001:10001"
            assert child.attrs["HostConfig"]["ReadonlyRootfs"]
            assert not child.attrs["HostConfig"]["PortBindings"]
            assert all(m["Destination"] != "/var/run/docker.sock" for m in child.attrs["Mounts"])
            env_names = {entry.split("=", 1)[0] for entry in child.attrs["Config"]["Env"]}
            assert not env_names & {"CLOUD_BROWSER_NODE_TOKEN", "CLOUD_BROWSER_PROFILE_STORE_KEY"}
        worker_networks = children["worker"].attrs["NetworkSettings"]["Networks"]
        assert len(worker_networks) == 1
        network = docker_client.networks.get(next(iter(worker_networks)))
        assert network.attrs["Internal"]
        assert network.attrs["Options"]["com.docker.network.bridge.gateway_mode_ipv4"] == "isolated"


async def ready(client: httpx.AsyncClient) -> None:
    for _ in range(40):
        try:
            if (await client.get("/health", timeout=2)).is_success:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(0.5)
    raise RuntimeError("Browser node did not become ready")


async def rfb(session: str, role: str, epoch: int, auth: dict[str, str]) -> None:
    async with connect(
        f"ws://{HOST}{session}/streams/{role}?epoch={epoch}",
        additional_headers=auth,
        proxy=None,
        open_timeout=10,
    ) as ws:
        frame = await asyncio.wait_for(ws.recv(), timeout=10)
        assert isinstance(frame, bytes) and frame.startswith(b"RFB ")


async def smoke() -> None:
    auth = {"Authorization": "Bearer " + os.environ["CLOUD_BROWSER_NODE_TOKEN"]}
    profile = {field: str(uuid4()) for field in ("profile_id", "tenant_id", "user_id")}
    session_id, next_id = str(uuid4()), str(uuid4())
    session, reopened = f"/sessions/{session_id}", f"/sessions/{next_id}"
    async with httpx.AsyncClient(
        base_url=f"http://{HOST}", headers=auth, timeout=70, trust_env=False
    ) as client:
        await ready(client)
        capability = (await client.get("/profiles/capability")).raise_for_status().json()
        assert capability["persistence_available"] is True
        node_id = str(UUID(capability["node_id"]))
        client.headers[NODE_ID_HEADER] = auth[NODE_ID_HEADER] = node_id
        created = []

        async def post(path: str, **body):
            response = await client.post(path, json=body)
            if not response.is_success:
                raise RuntimeError(
                    f"{path.rsplit('/', 1)[1]} failed ({response.status_code}): {response.text}"
                )
            return response.json()

        async def open_session(path: str):
            created.append(path)
            result = await post(path + "/ensure", origins=["*"], epoch=1, **profile)
            assert result["status"] == "ready"

        async def observe(path: str, epoch: int):
            result = await post(
                path + "/command",
                epoch=epoch,
                request_id=str(uuid4()),
                operation="observe",
                payload={},
            )
            assert result["url"] == "about:blank"

        try:
            await open_session(session)
            wrong_node = await client.post(session + "/stop", headers={NODE_ID_HEADER: str(uuid4())})
            assert wrong_node.status_code == 409
            assert_container_isolation(session_id)
            await observe(session, 1)
            await rfb(session, "view", 1, auth)
            await post(session + "/control", epoch=2, mode="human")
            await rfb(session, "control", 2, auth)
            await post(session + "/control", epoch=3, mode="agent")
            await observe(session, 3)
            stopped = await post(session + "/stop")
            assert stopped == {"status": "stopped", "profile_snapshot_status": "saved"}
            created.remove(session)
            await open_session(reopened)
            await observe(reopened, 1)
        finally:
            for path in created:
                await post(path + "/stop")
    print(
        "Unified image passed Chromium launch, isolation, view/control streaming, handback and profile restore."
    )


if __name__ == "__main__":
    asyncio.run(smoke())
