#!/usr/bin/env python3
"""Regression tests: the hub subscription must be refreshed for as long as the
integration runs, whatever state MQTT is in.

Raised on issue #19 by @scampos1968: the current value ``multipleDeviceStatus``
returns only follows a sensor while somebody is subscribed to its hub (the
RainPoint app subscribes when it opens). With no subscriber it freezes for
hours while the app's charts keep every reading. One ``subscribeStatus`` call
keeps it fresh for 16-32 minutes.

The integration already calls ``subscribeStatus`` every ~8.5 minutes, but only
as part of the MQTT renewal chain, and that chain could stop for good:

1. A failed ``subscribeStatus`` at startup fell back to stored credentials and
   never scheduled a renewal.
2. A renewal reply without ``expire`` scheduled no next renewal.
3. Polling-only setups (no paho, no MQTT credentials, MQTT connect failed)
   never called it at all.

``_async_subscription_keepalive`` runs on a fixed interval and repairs all
three: if the last successful subscribe is older than the limit, it renews
MQTT (when there is a client) or subscribes directly (when there is none).

Runs in the ha-test container against the deployed integration at /config.
"""
import asyncio
import sys
import time

sys.path.insert(0, "/config")

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


import custom_components.homgar as hg  # noqa: E402
from custom_components.homgar import const as hg_const  # noqa: E402
from custom_components.homgar.api.client import HomGarApiError, HomGarClient  # noqa: E402

keepalive = getattr(hg, "_async_subscription_keepalive", None)
max_age = getattr(hg, "_SUBSCRIBE_KEEPALIVE_MAX_AGE_SECONDS", None)

print("\n🧪 the keepalive exists and refreshes well inside the 16-minute window")
check("_async_subscription_keepalive is defined", callable(keepalive))
check("the staleness limit leaves headroom under 16 minutes",
      isinstance(max_age, (int, float)) and 0 < max_age <= 12 * 60, f"got {max_age!r}")
interval = getattr(hg, "_SUBSCRIBE_KEEPALIVE_INTERVAL", None)
check("the check interval plus the limit stays under 16 minutes",
      interval is not None and max_age is not None
      and interval.total_seconds() + max_age < 16 * 60, f"interval={interval!r}")


class FakeApi:
    def __init__(self, last=None, fail=False):
        self.last_subscribe_status_ok = last
        self.fail = fail
        self.calls = []

    async def subscribe_status(self, hid, hubs, hids):
        self.calls.append((hid, hubs, hids))
        if self.fail:
            raise HomGarApiError("subscribeStatus failed: {'code': 500}")
        self.last_subscribe_status_ok = time.monotonic()
        return {"deviceName": "dn", "deviceSecret": "ds", "productKey": "pk"}


class FakeCoordinator:
    data = {"hubs": [{"mid": 1, "hid": 7, "name": "Hub"}]}


class FakeEntry:
    entry_id = "e1"
    title = "test"
    data = {hg_const.CONF_HIDS: [7]}


class FakeHass:
    def __init__(self, api, mqtt_client=None, retry_count=0):
        self.data = {hg_const.DOMAIN: {"e1": {
            "client": api, "coordinator": FakeCoordinator(),
            "mqtt_client": mqtt_client, "_mqtt_renewal_retry_count": retry_count}}}


renewals = []


async def fake_renew(hass, entry):
    renewals.append(entry.entry_id)
    hass.data[hg_const.DOMAIN][entry.entry_id]["client"].last_subscribe_status_ok = time.monotonic()
    return True


async def run(api, **kw):
    renewals.clear()
    await keepalive(FakeHass(api, **kw), FakeEntry())


async def main():
    if not callable(keepalive):
        return
    hg._async_renew_mqtt_subscription = fake_renew

    print("\n🧪 a recent subscribe is left alone")
    api = FakeApi(last=time.monotonic() - 60)
    await run(api, mqtt_client=object())
    check("no renewal when the last subscribe is a minute old", renewals == [], f"{renewals}")
    check("no direct subscribe either", api.calls == [], f"{api.calls}")

    print("\n🧪 startup subscribe failed, MQTT running on stored credentials")
    api = FakeApi(last=None)
    await run(api, mqtt_client=object())
    check("a renewal is started, which restarts the renewal chain", renewals == ["e1"], f"{renewals}")
    check("no bare subscribe that could rotate the live MQTT session", api.calls == [], f"{api.calls}")

    print("\n🧪 renewal chain died (no expire) and the last subscribe is stale")
    api = FakeApi(last=time.monotonic() - (max_age + 30))
    await run(api, mqtt_client=object())
    check("a renewal is started", renewals == ["e1"], f"{renewals}")

    print("\n🧪 a renewal retry is already pending")
    api = FakeApi(last=None)
    await run(api, mqtt_client=object(), retry_count=2)
    check("the keepalive does not start a second chain", renewals == [], f"{renewals}")

    print("\n🧪 polling only: no MQTT client")
    api = FakeApi(last=None)
    await run(api, mqtt_client=None)
    check("subscribeStatus is called directly", len(api.calls) == 1, f"{api.calls}")
    check("it uses the hub's home and the selected homes",
          api.calls and api.calls[0][0] == 7 and api.calls[0][2] == [7], f"{api.calls}")
    check("no MQTT renewal is attempted", renewals == [], f"{renewals}")

    print("\n🧪 polling only, the subscribe fails")
    api = FakeApi(last=None, fail=True)
    raised = None
    try:
        await run(api, mqtt_client=None)
    except Exception as e:  # noqa: BLE001
        raised = e
    check("the failure does not escape the timer callback", raised is None, f"{raised!r}")

    print("\n🧪 polling only, no hubs known yet")
    api = FakeApi(last=None)
    hass = FakeHass(api, mqtt_client=None)
    hass.data[hg_const.DOMAIN]["e1"]["coordinator"] = type("C", (), {"data": {"hubs": []}})()
    await keepalive(hass, FakeEntry())
    check("nothing is called without a hub", api.calls == [], f"{api.calls}")

    print("\n🧪 the entry was unloaded before the timer fired")
    hass = FakeHass(FakeApi())
    hass.data[hg_const.DOMAIN].pop("e1")
    raised = None
    try:
        await keepalive(hass, FakeEntry())
    except Exception as e:  # noqa: BLE001
        raised = e
    check("a missing entry is ignored", raised is None, f"{raised!r}")

    print("\n🧪 HomGarClient records when subscribeStatus last succeeded")
    client = HomGarClient.__new__(HomGarClient)
    client._base_url = "https://example.invalid"
    client._token = "t"
    client._mqtt_credentials = {}
    client.last_subscribe_status_ok = None

    async def no_auth():
        return None

    replies = []

    async def fake_request_json(method, url, **kw):
        return replies.pop(0)

    client._ensure_auth = no_auth
    client._auth_headers = lambda: {}
    client._request_json = fake_request_json

    replies.append({"code": 500})
    try:
        await client.subscribe_status(7, [{"mid": 1, "hid": 7}], [7])
    except HomGarApiError:
        pass
    check("a failed call leaves the timestamp unset",
          client.last_subscribe_status_ok is None, f"{client.last_subscribe_status_ok!r}")

    before = time.monotonic()
    replies.append({"code": 0, "data": {"deviceName": "dn"}})
    await client.subscribe_status(7, [{"mid": 1, "hid": 7}], [7])
    check("a successful call stamps the time",
          isinstance(client.last_subscribe_status_ok, float)
          and client.last_subscribe_status_ok >= before,
          f"{client.last_subscribe_status_ok!r}")

    fresh = HomGarClient("27", "a@b.c", "pw", session=None)
    check("a new client starts with no subscribe recorded",
          getattr(fresh, "last_subscribe_status_ok", "missing") is None,
          f"{getattr(fresh, 'last_subscribe_status_ok', 'missing')!r}")


asyncio.run(main())

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
