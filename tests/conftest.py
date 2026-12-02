"""Shared pytest fixtures.

`fake_overleaf`: a started `tests.fake_overleaf.FakeOverleaf` on a free 127.0.0.1 port.
Attributes: base_url, cookie_file, project_id, user_id, other_user_id, doc_ids
({"main.tex", "sections/intro.tex", "legacy-history.tex"}), file_ids, folder_ids, thread_id;
control API: inject_edit, emit_to_all, emit_ot_update_error, disconnect_all,
disconnect_client, hold_acks, reject_connections_with, doc_text, doc_version.
"""

import pytest

from tests.fake_overleaf import FakeOverleaf

# Short timers so heartbeat and connected-user paths run within a test.
TEST_HEARTBEAT_INTERVAL_S = 0.2
TEST_HEARTBEAT_TIMEOUT_S = 5.0
TEST_CLIENT_REFRESH_DELAY_S = 0.05


@pytest.fixture
async def fake_overleaf(tmp_path):
    """Fresh fake server per test (state is mutated by edits and file operations)."""
    server = FakeOverleaf(
        tmp_path,
        heartbeat_interval_s=TEST_HEARTBEAT_INTERVAL_S,
        heartbeat_timeout_s=TEST_HEARTBEAT_TIMEOUT_S,
        client_refresh_delay_s=TEST_CLIENT_REFRESH_DELAY_S,
    )
    await server.start()
    yield server
    await server.stop()
