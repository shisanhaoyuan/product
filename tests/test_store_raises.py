import json
import time
import httpx
import pytest

from catalog import store_raises, store_price_watch
from catalog.models import ImportBundle
from catalog.walmart_publishing_client import WalmartPublishingClient
from test_prelisting import product
from test_store_items import ca_offers, offers, vault, change


def fixture(store, monkeypatch, n=4):
    c, remote, sid, _ = store
    currency = remote.item()["price"]["currency"]
    market = "Amazon_CA" if currency == "CAD" else "Amazon"
    items = [
        product(
            i,
            sku=f"S{i:03}",
            source=market,
            variants=[],
            source_facts={"price_source": "KEEPA_NEW", "selected_price": 30, "currency": currency},
        )
        for i in range(n)
    ]
    c.app.state.catalog.ingest(ImportBundle(namespace="test", label="test", listings=items))
    live = {item.sku: remote.item() | {"sku": item.sku} for item in items}
    feeds, reads, faults = [], [], []

    def handler(r):
        if r.url.path == "/v3/items":
            reads.append(r.url.params)
            start = 0 if r.url.params["nextCursor"] == "*" else int(r.url.params["nextCursor"])
            return httpx.Response(
                200,
                json=dict(
                    totalItems=len(live),
                    nextCursor=str(start + 50),
                    ItemResponse=list(live.values())[start : start + 50],
                ),
            )
        if r.url.path == "/v3/feeds":
            assert r.method == "POST" and r.url.params["feedType"] == "PRICE_AND_PROMOTION"
            assert r.headers["content-type"] == "application/json"
            payload = json.loads(r.content)
            header = payload["MPItemFeedHeader"]
            if currency == "CAD":
                assert header["mart"] == "WALMART_CA" and header["locale"] == ["en", "fr"]
                field = "Price"
            else:
                assert header["businessUnit"] == "WALMART_US" and header["locale"] == "en"
                field = "Promo&Discount"
            assert all(set(i) == {field} and set(i[field]) == {"sku", "price"} for i in payload["MPItem"])
            feeds.append({i[field]["sku"]: i[field]["price"] for i in payload["MPItem"]})
            if faults:
                return httpx.Response(faults.pop(0), headers={"Retry-After": "680"})
            return httpx.Response(200, json=dict(feedId=str(len(feeds))))
        if r.url.path.startswith("/v3/feeds/"):
            feed = r.url.path.split("/")[-1]
            rows = [
                dict(sku=sku, ingestionStatus="DATA_ERROR" if sku == "S001" else "SUCCESS")
                for sku in feeds[int(feed) - 1]
            ]
            offset = int(r.url.params["offset"])
            return httpx.Response(
                200,
                json=dict(
                    feedId=feed,
                    feedStatus="PROCESSED",
                    itemsReceived=len(rows),
                    itemDetails={"itemIngestionStatus": rows[offset : offset + int(r.url.params["limit"])]},
                ),
            )
        return remote.handler(r)

    c.app.state.walmart_publisher = WalmartPublishingClient(httpx.MockTransport(handler))
    monkeypatch.setattr(store_raises, "PAGE_PAUSE", 0)
    api = f"/api/store-items/{sid}"
    assert c.get(api + "/ranking?metric=catalog&warm=true").json()["state"] == "loading"
    return c, api, live, feeds, reads, faults


def plan(c, api):
    page = c.get(api + "/ranking?metric=catalog&advice=up").json()
    return dict(snapshot=page["snapshot"], fingerprint=page["raise_plan"]["fingerprint"])


def due(c):
    with c.app.state.catalog.connect() as db:
        db.execute("UPDATE store_raise_jobs SET next_at=0,send_after=0")
    store_raises.tick(c.app)


def test_batches_across_pages_and_failures(ca_offers, monkeypatch):
    monkeypatch.setattr(store_raises, "BATCH_SIZE", 51)
    c, api, live, feeds, reads, _ = fixture(ca_offers, monkeypatch, 55)
    query = api + "/ranking?metric=catalog&advice=up"
    original = store_price_watch.product_quotes
    parsed = []

    def record(*args):
        parsed.append(1)
        return original(*args)

    monkeypatch.setattr(store_price_watch, "product_quotes", record)
    assert c.get(query).json()["total"] == 55
    parsed.clear()
    assert len(c.get(query + "&page=2").json()["items"]) == 5 and not parsed
    payload = plan(c, api)
    assert len(reads) == 2
    assert c.post(api + "/raises", json=payload | {"target": "1"}).status_code == 422
    result = c.post(api + "/raises", json=payload)
    assert result.json()["parts"] == 2, result.text
    assert c.post(api + "/raises", json=payload).status_code == 409
    live["S002"]["price"]["amount"] = 90
    live["S003"]["lifecycleStatus"] = "RETIRED"
    store_raises.tick(c.app)
    assert len(feeds) == 1 and len(feeds[0]) == 49 and set(feeds[0].values()) == {33.99}
    assert not {"S002", "S003"}.intersection(feeds[0])
    assert c.get(api + "/raises").json()["counts"] == dict(pending=53, skipped=2)
    store_raises.tick(c.app)
    assert len(feeds) == 1
    with c.app.state.catalog.connect() as db:
        assert db.execute("SELECT send_after FROM store_raise_jobs").fetchone()[0] >= int(time.time()) + 360
    due(c)
    due(c)
    due(c)
    result = c.get(api + "/raises?sku=S054").json()
    assert len(feeds) == 2 and len(feeds[1]) == 4
    assert result["state"] == "done" and result["counts"] == dict(verified=52, failed=1, skipped=2)
    assert result["visible"][0]["target"] == "33.99"
    assert c.get(query).json()["total"] == 2
    assert len(reads) == 6


@pytest.mark.parametrize("status", [429, 503])
def test_price_throttling_and_unknown_ack(offers, monkeypatch, status):
    c, api, _, feeds, _, faults = fixture(offers, monkeypatch)
    faults.append(status)
    payload = plan(c, api)
    assert c.post(api + "/raises", json=payload).status_code == 200
    store_raises.tick(c.app)
    assert len(feeds) == 1
    if status == 429:
        with c.app.state.catalog.connect() as db:
            assert db.execute("SELECT next_at FROM store_raise_jobs").fetchone()[0] >= int(time.time()) + 670
        due(c)
        assert len(feeds) == 2
    else:
        due(c)
        assert len(feeds) == 1
        assert c.get(api + "/raises").json()["counts"] == dict(pending=4)
        assert c.post(api + "/raises", json=payload).status_code == 409


def test_legacy_conflicts_and_stale_operator(ca_offers, monkeypatch):
    c, api, _, feeds, _, _ = fixture(ca_offers, monkeypatch)
    settings = "/api/store-items/price-settings"
    store = c.get(settings).json()[0]
    partner = store["partner_id"]

    def old(user, value):
        with c.app.state.catalog.connect() as db:
            db.execute(
                "INSERT INTO store_price_settings VALUES(?,?,?,?,?)",
                (user, store["id"], partner, "CA", value),
            )

    old(1, "1.34")
    assert c.get(settings).json()[0]["multiplier"] == "1.34"
    old(2, "1.5")
    assert c.get(settings).json()[0]["conflicts"] == ["1.34", "1.5"]
    assert c.get(api + "/ranking?metric=catalog&advice=up").json()["total"] == 0
    body = dict(partner=partner, multiplier="1.2", version=0)
    assert c.post(api + "/price-settings", json=body).json()["version"] == 1
    payload = plan(c, api)
    assert c.post(api + "/price-settings", json=body | {"multiplier": "1.7"}).status_code == 409
    assert c.post(api + "/price-settings", json=body | {"version": 1, "multiplier": "1.7"}).status_code == 200
    assert c.post(api + "/raises", json=payload).status_code == 409
    assert c.post(api + "/raises", json=plan(c, api)).status_code == 200
    assert c.post(api + "/price-settings", json=body | {"version": 2}).status_code == 200
    store_raises.tick(c.app)
    assert not feeds and c.get(api + "/raises").json()["counts"] == dict(skipped=4)


def test_one_price_patches_cached_filter_without_platform_reload(offers):
    c, remote, sid, bound = offers
    api = f"/api/store-items/{sid}"
    page = c.get(api).json()
    c.app.state.catalog.ingest(
        ImportBundle(
            namespace="test",
            label="test",
            listings=[
                product(
                    sku="REMOTE-ONLY",
                    variants=[],
                    source_facts={"price_source": "KEEPA_NEW", "selected_price": 27, "currency": "USD"},
                )
            ],
        )
    )
    with c.app.state.catalog.connect() as db:
        db.execute(
            "INSERT INTO walmart_store_rankings VALUES(?,'catalog',?,?,'test','ready',?,'','')",
            (sid, page["partner"], page["revision"], int(time.time())),
        )
        db.execute(
            "INSERT INTO walmart_store_rank_items VALUES(?,'catalog','REMOTE-ONLY',0,0,?)",
            (sid, json.dumps(page["items"][0])),
        )
    assert c.get(api + "/ranking?metric=catalog&advice=up").json()["total"] == 1
    assert c.post(api + "/changes", json=change(bound)).json()["status"] == "verified"
    assert c.get(api + "/ranking?metric=catalog&advice=up").json()["total"] == 0
    assert c.get(api + "/ranking?metric=catalog&advice=down").json()["items"][0]["price"] == "30"
    assert sum(r.url.path == "/v3/items" for r in remote.calls) == 1


@pytest.mark.parametrize('updated', [4.25, 6, None])
def test_raise_rechecks_seller_shipping_and_sends_only_item_price(ca_offers, monkeypatch, updated):
    remote = ca_offers[1]
    remote.shipping = 4.25
    c, api, _, feeds, _, _ = fixture(ca_offers, monkeypatch, 2)
    query = api + '/ranking?metric=catalog&advice=up'
    page = c.get(query).json()
    assert page['total'] == 2 and page['items'][0]['comparison']['suggested'] == '29.74'
    assert c.post(api + '/raises', json=plan(c, api)).status_code == 200
    remote.shipping = updated
    store_raises.tick(c.app)
    if updated == 4.25:
        assert feeds == [{'S000': 29.74, 'S001': 29.74}]
    else:
        assert not feeds and c.get(api + '/raises').json()['counts'] == dict(skipped=2)
        if updated is None:
            assert c.get(query).json()['total'] == 0
        else:
            assert c.get(query).json()['items'][0]['comparison']['suggested'] == '27.99'
