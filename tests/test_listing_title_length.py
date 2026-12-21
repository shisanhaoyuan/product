"""标题按 Unicode 字符计数，品牌、空格与标点均占用长度。"""
from catalog.listing_titles import branded_title, brand_errors, limit_title_characters


def test_title_cap_includes_brand_and_is_idempotent():
    title = ' '.join(f'feature{n}' for n in range(220))
    limited = branded_title(title, 'My Home')
    assert len(limited) <= 199
    assert limited.startswith('My Home feature0')
    assert limited.split()[-1] in title.split()
    assert branded_title(limited, 'My Home') == limited


def test_exact_character_boundary_and_unbroken_unicode():
    title = 'A' * 199
    assert limit_title_characters(title) == title
    assert limit_title_characters(title + 'B') == title
    assert limit_title_characters('床' * 200) == '床' * 199
    assert limit_title_characters('🛏' * 200) == '🛏' * 199
    assert limit_title_characters('x' * 190 + ' longword12345') == 'x' * 190
    assert limit_title_characters('x' * 194 + ' word extra') == 'x' * 194 + ' word'
    assert limit_title_characters('x' * 195 + ' word extra') == 'x' * 195


def test_final_validation_rejects_overlong_unprocessed_title():
    visible = {'brand': 'Myxchome', 'productName': 'Myxchome ' + 'x' * 190}
    assert not brand_errors(visible, 'Myxchome', [])
    visible['productName'] += 'x'
    assert any('199 个字符' in error['message'] for error in brand_errors(visible, 'Myxchome', []))
    visible['productName'] = branded_title(visible['productName'], 'Myxchome')
    assert not brand_errors(visible, 'Myxchome', [])
