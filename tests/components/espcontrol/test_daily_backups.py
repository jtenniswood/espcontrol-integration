"""Exercise panel exports through HA options, timers and a real HTTP client."""

from datetime import timedelta
from hashlib import md5
import json
from urllib.request import parse_http_list, parse_keqv_list

from aiohttp import web
import pytest
from homeassistant.util import dt as dt_util
from tests.ha_helpers import async_fire_time_changed
from test_lifecycle import panel_entry

from custom_components.espcontrol import backup

# Same saved layout encoded with the firmware editor's flat and graph encoders.
PAYLOADS = {
    2: "RVBDRgEAEAA4AAAAAwAAAAELAGVzcDMyLXA0LTg2AhYAAWxpZ2h0LmtpdGNoZW47S2l0Y2hlbgQOAAxidXR0b25fb3JkZXIx",
    3: "RVBDRgIAEACJAAAACgAAAAELAGVzcDMyLXA0LTg2AgMAAQAxAg8AAgBsaWdodC5raXRjaGVuAgkAAwBLaXRjaGVuAhcABABsaWdodC5raXRjaGVuO0tpdGNoZW4CDgAFAGJ1dHRvbl9vcmRlcgMEAAEAAgAECQAAAP////8BAAAFDwABAAAAAQADAAEBAAMABAAHBAAFAAEA",
}


def export(version):
    return json.dumps({
        "format": "espcontrol.backup", "version": version, "device": "esp32-p4-86",
        "identity": {"mac_suffix": "eeff"}, "settings": {}, "screen": {},
        "buttons": [{"entity": "light.kitchen", "label": "Kitchen"}], "subpages": {},
        "native_config": {"device_profile": "esp32-p4-86", "document_version": version - 1,
                          "payload": PAYLOADS[version]},
    }).encode()


@pytest.mark.parametrize("version", [2, 3])
def test_native_export_keeps_exact_bytes_and_rotates_only_this_panel(tmp_path, version):
    directory = tmp_path / "panel"
    raw = export(version)
    for day in range(1, 10):
        backup._save_export(directory / f"2026-12-{day:02}.json", raw, None)
    paths = sorted(directory.iterdir())
    assert [path.name for path in paths] == [f"2026-12-{day:02}.json" for day in range(3, 10)]
    assert paths[-1].read_bytes() == raw
    assert paths[-1].stat().st_mode & 0o077 == 0
    for bad in (b"{}", raw[:-10], raw.replace(b"RVBD", b"AAAA"), raw.replace(b"eeff", b"dead")):
        with pytest.raises(ValueError):
            backup._save_export(paths[-1], bad, "aa:bb:cc:dd:ee:ff")
        assert paths[-1].read_bytes() == raw


async def test_schedule_recovery_restart_and_disable(hass, tmp_path, freezer, socket_enabled, aiohttp_server):
    calls = []
    raw = export(3)
    status = 503

    async def respond(request):
        calls.append(request)
        return web.Response(body=raw if status == 200 else b"", status=status)

    app = web.Application()
    app.router.add_get("/api/v1/backup", respond)
    server = await aiohttp_server(app)
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert not calls
    freezer.move_to("2026-12-01 12:00:00+00:00")
    options = {"host": "127.0.0.1", "web_port": server.port, "daily_backups": True}
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], options)
    await hass.async_block_till_done(wait_background_tasks=True)
    directory = tmp_path / "espcontrol_backups" / entry.entry_id
    assert len(calls) == 1 and not directory.exists()

    async def advance(hours):
        freezer.tick(timedelta(hours=hours))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)

    status = 200
    await advance(1)
    assert (directory / "2026-12-01.json").read_bytes() == raw
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await advance(1)
    assert len(calls) == 2
    await advance(24)
    assert (directory / "2026-12-02.json").read_bytes() == raw
    options["daily_backups"] = False
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], options)
    await hass.async_block_till_done()
    await advance(24)
    assert len(calls) == 3


async def test_digest_backup_and_credentials_flow(hass, tmp_path, socket_enabled, aiohttp_server):
    headers = []
    async def protected(request):
        auth = request.headers.get("Authorization", "")
        headers.append(auth)
        if not auth:
            return web.Response(status=401, headers={"WWW-Authenticate":
                'Digest realm="panel", nonce="abcd", algorithm=MD5, qop="auth", opaque="ef"'})
        assert auth.startswith("Digest ")
        fields = parse_keqv_list(parse_http_list(auth.removeprefix("Digest ")))
        def digest(text):
            return md5(text.encode(), usedforsecurity=False).hexdigest()
        ha1 = digest("owner:panel:secret")
        ha2 = digest("GET:/api/v1/backup")
        expected = digest(f"{ha1}:abcd:{fields['nc']}:{fields['cnonce']}:auth:{ha2}")
        if fields["username"] != "owner" or fields["response"] != expected:
            return web.Response(status=401)
        return web.Response(body=export(2))

    app = web.Application()
    app.router.add_get("/api/v1/backup", protected)
    server = await aiohttp_server(app)
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    values = {"host": "127.0.0.1", "web_port": server.port,
              "daily_backups": True, "backup_username": "owner"}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["errors"] == {"backup_password": "missing_password"}
    await hass.config_entries.options.async_configure(result["flow_id"], {**values, "backup_password": "secret"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(headers) == 2
    files = list((tmp_path / "espcontrol_backups" / entry.entry_id).glob("*.json"))
    assert len(files) == 1 and files[0].read_bytes() == export(2)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert "secret" not in str(flow["data_schema"].schema)
    await hass.config_entries.options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["backup_password"] == "secret"


@pytest.mark.parametrize("failure", ["redirect", "oversized", "incomplete"])
async def test_failed_fetch_preserves_prior_backup(
    hass, tmp_path, socket_enabled, aiohttp_server, monkeypatch, failure
):
    requests = []
    raw = export(2)

    async def respond(request):
        requests.append(request.path)
        if failure == "redirect":
            raise web.HTTPFound("/elsewhere")
        if failure == "oversized":
            return web.Response(body=raw + b" ")
        return web.Response(body=raw[:-1])

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    server = await aiohttp_server(app)
    monkeypatch.setattr(backup, "MAX_EXPORT_BYTES", len(raw))
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass, options={"daily_backups": True, "host": "127.0.0.1", "web_port": server.port})
    directory = tmp_path / "espcontrol_backups" / entry.entry_id
    directory.mkdir(parents=True)
    previous = directory / "2020-01-01.json"
    previous.write_bytes(raw)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert requests == ["/api/v1/backup"]
    assert list(directory.iterdir()) == [previous]
    assert previous.read_bytes() == raw
