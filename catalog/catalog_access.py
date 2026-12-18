"""Only Amazon collector imports are private. Other business workflows stay shared."""
from fastapi import HTTPException, Request

from .amazon_markets import MARKETS
from .database import is_postgres

COLLECTOR_NAMESPACES = tuple(m['namespace'] for m in MARKETS.values())


def shared_file(bundle):
    # Restoring a collector export via JSON must create a public copy without
    # overwriting a private row with the same external ID.
    if bundle.namespace in COLLECTOR_NAMESPACES:
        return bundle.model_copy(update={'namespace': 'json-' + bundle.namespace})
    return bundle


def catalog_actor(request: Request):
    if request.app.state.auth is None:
        return None
    user = request.state.user
    return None if user['catalog_admin'] else user['id']


def visibility(actor_id, alias='listings'):
    """Only call with internal SQL aliases, never client-supplied identifiers."""
    if actor_id is None:
        return '1=1', []
    marks = ','.join('?' for _ in COLLECTOR_NAMESPACES)
    return (f'({alias}.namespace NOT IN ({marks}) OR {alias}.id IN '
            '(SELECT listing_id FROM amazon_catalog_owners WHERE actor_id=?))',
            [*COLLECTOR_NAMESPACES, actor_id])


def can_open(db, listing_id, actor_id):
    if actor_id is None:
        return True
    clause, args = visibility(actor_id)
    return bool(db.execute(f'SELECT 1 FROM listings WHERE id=? AND {clause}',
                           [listing_id, *args]).fetchone())


def check_product(request: Request):
    """Dependency shared by product details, snapshots, edits, capture and image routes."""
    lid = request.path_params.get('listing_id') or request.path_params.get('lid')
    actor = catalog_actor(request)
    if not lid or actor is None:
        return
    with request.app.state.catalog.connect() as db:
        if can_open(db, lid, actor):
            return
        # A shared batch can still collect its own pending targets. The capture
        # handler additionally checks the lease, platform SKU, child and ASIN.
        jid = request.headers.get('X-Generation-Job')
        if jid and request.scope['route'].path in {
            '/api/products/{lid}/source-capture/context',
            '/api/products/{lid}/source-capture',
            '/api/products/{lid}/source-capture/browser',
            '/api/products/{lid}/source-capture/replacement/{asin}',
        } and (request.method == 'POST' or request.scope['route'].path.endswith('/context')):
            if db.execute("""SELECT 1 FROM listing_generation_jobs j
                    JOIN prelisting_items i ON i.batch_id=j.batch_id
                    WHERE j.id=? AND j.actor_id=? AND j.state='awaiting_sources' AND i.listing_id=?""",
                    (jid, actor, lid)).fetchone():
                return
    raise HTTPException(404, '商品不存在')


def backfill_owners(db):
    # The collector receipt records exactly the saved roots. Do not assign
    # failed/stale roots or infer ownership from edits or batch operations.
    items = ("json_array_elements_text(j.result_json::json->'listing_ids') AS ids(value)"
             if is_postgres(db) else "json_each(j.result_json,'$.listing_ids') AS ids")
    db.execute(f"""INSERT INTO amazon_catalog_owners(listing_id,actor_id)
        SELECT l.id,j.actor_id FROM amazon_import_jobs j CROSS JOIN {items}
        JOIN listings l ON l.id=ids.value
        WHERE j.state='complete' AND j.actor_id>0
        ON CONFLICT DO NOTHING""")


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS amazon_catalog_owners(
        listing_id TEXT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
        actor_id BIGINT NOT NULL, PRIMARY KEY(actor_id,listing_id))""")
    if not db.execute('SELECT 1 FROM migrations WHERE version=30').fetchone():
        backfill_owners(db)
        db.execute('INSERT INTO migrations VALUES(30) ON CONFLICT DO NOTHING')
