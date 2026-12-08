"""标题含品牌最多 199 个词，边界处理不切断单词且可重复执行。"""
from catalog.listing_titles import branded_title, brand_errors, limit_title_words


def test_title_cap_includes_brand_and_is_idempotent():
    title = ' '.join(f'feature{n}' for n in range(220))
    limited = branded_title(title, 'My Home')
    assert len(limited.split()) == 199
    assert limited.startswith('My Home feature0')
    assert limited.endswith('feature196')
    assert branded_title(limited, 'My Home') == limited


def test_title_at_boundary_preserves_complete_words_and_whitespace():
    title = '\t'.join(['24.5-inch'] * 199)
    assert limit_title_words(title) == title
    assert limit_title_words(title + '\nextra') == title
    assert len(branded_title('word ' * 200, '').split()) == 199


def test_final_validation_rejects_overlong_unprocessed_title():
    visible = {'brand': 'Myxchome', 'productName': 'Myxchome ' + 'word ' * 199}
    assert any('199' in error['message'] for error in brand_errors(visible, 'Myxchome', []))
    visible['productName'] = branded_title(visible['productName'], 'Myxchome')
    assert not brand_errors(visible, 'Myxchome', [])
