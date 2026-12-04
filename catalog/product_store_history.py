"""Display local plans and actual marketplace results without conflating the two."""
import json


def histories(db, listing_ids):
    result={lid:[] for lid in listing_ids}
    if not result:return result
    marks=','.join('?' for _ in result)
    pairs=db.execute(f'''SELECT target.id AS target_id,related.id AS related_id
        FROM listings target JOIN listings related ON related.product_id=target.product_id
        WHERE target.id IN ({marks})''',list(result)).fetchall()
    targets={}
    for pair in pairs:targets.setdefault(pair['related_id'],[]).append(pair['target_id'])
    if not targets:return result
    marks=','.join('?' for _ in targets)
    # 每个批次只取一次完整预览，避免相同的大 JSON 随每个商品重复传输及解码。
    members={}
    for pair in db.execute(f'SELECT listing_id,batch_id FROM prelisting_items WHERE listing_id IN ({marks})',list(targets)):
        members.setdefault(pair['batch_id'],set()).add(pair['listing_id'])
    if not members:return result
    bids=list(members);attempts={}
    marks=','.join('?' for _ in bids)
    for attempt in db.execute(f'SELECT id,batch_id,state,results_json,rows_json FROM walmart_listing_attempts WHERE batch_id IN ({marks}) ORDER BY created_at,id',bids):
        outcomes=json.loads(attempt['results_json'])
        for row in json.loads(attempt['rows_json']):
            status=outcomes.get(row['platform_sku'],{}).get('status',attempt['state'] if attempt['state'] in ('sending','processing','failed') else 'unknown')
            attempts[(attempt['batch_id'],row['platform_sku'])]=(status,attempt['id'])
    records=db.execute(f"""SELECT b.id,b.status,b.preview_json,b.updated_at,t.batch_id AS trashed
        FROM prelisting_batches b LEFT JOIN prelisting_batch_trash t ON t.batch_id=b.id
        WHERE b.id IN ({marks}) ORDER BY b.created_at DESC,b.id DESC""",bids)
    for record in records:
        preview=json.loads(record['preview_json'])
        for item in preview['items']:
            if item['listing_id'] not in members[record['id']]:continue
            counts={};aid=''
            for variant in item['variants']:
                status,attempt_id=attempts.get((record['id'],variant.get('platform_sku')),
                    ('cancelled' if record['status']=='cancelled' else 'draft',''))
                counts[status]=counts.get(status,0)+1
                aid=attempt_id or aid
            if not aid and (record['status']=='cancelled' or record['trashed']):continue
            entry=dict(store_id=preview['store']['id'],store_name=preview['store']['name'],brand=preview['brand'],
                batch_id=record['id'],attempt_id=aid,counts=counts,updated_at=record['updated_at'])
            for target in targets[item['listing_id']]:
                if entry not in result[target]:result[target].append(entry)
    return result
