from catalog.listing_submit_queue import small_feeds


def test_small_feeds_limits_products_and_keeps_first_submission_variant_groups_together():
    rows = [{'platform_sku': f'sku-{index}'} for index in range(11)]
    rows[0]['platform_sku'] = 'parent'
    rows[1]['platform_sku'] = 'child'
    groups = [{'group_id': 'variant-family', 'submission_mode': 'together',
               'retry_skus': [], 'skus': ['parent', 'child']}]
    headers = {row['platform_sku']: {'locale': 'en'} for row in rows}

    batches = list(small_feeds(rows, groups, headers, 5))

    assert [[row['platform_sku'] for row in batch] for batch in batches] == [
        ['parent', 'child', 'sku-2', 'sku-3', 'sku-4'],
        ['sku-5', 'sku-6', 'sku-7', 'sku-8', 'sku-9'],
        ['sku-10'],
    ]


def test_first_listing_variant_family_larger_than_limit_stays_intact():
    rows = [{'platform_sku': f'sku-{index}'} for index in range(7)]
    groups = [{'group_id': 'large-variant-family', 'submission_mode': 'together',
               'retry_skus': [], 'skus': [row['platform_sku'] for row in rows[:6]]}]
    headers = {row['platform_sku']: {'locale': 'en'} for row in rows}

    batches = list(small_feeds(rows, groups, headers, 5))

    assert [len(batch) for batch in batches] == [6, 1]
    assert [row['platform_sku'] for row in batches[0]] == [f'sku-{index}' for index in range(6)]


def test_feed_header_partitions_keep_original_order_within_each_feed():
    rows = [{'platform_sku': sku} for sku in ['a-us', 'b-ca', 'c-us', 'd-ca']]
    groups = []
    headers = {row['platform_sku']: {'mart': 'US' if row['platform_sku'].endswith('us') else 'CA'}
               for row in rows}

    batches = list(small_feeds(rows, groups, headers, 3))

    assert [[row['platform_sku'] for row in batch] for batch in batches] == [
        ['a-us', 'c-us'], ['b-ca', 'd-ca']]
