from catalog.listing_variants import set_variant_value, source_value, variant_value, variant_view


def test_variant_color_is_stored_separately_from_product_color():
    row = {'visible': {'color': 'White'}}

    set_variant_value(row, 'color', 'White**2 Pack')

    assert row['visible']['color'] == 'White'
    assert row['variant_values']['color'] == 'White**2 Pack'
    assert variant_value(row, 'color') == 'White**2 Pack'
    assert variant_view(row)['visible']['color'] == 'White**2 Pack'


def test_source_color_accepts_singleton_attribute_and_unambiguous_white_title():
    shape = {'type': 'string'}

    assert source_value({'attributes': {'Color': ['White']}}, 'color', shape) == 'White'
    assert source_value({'copy': {'title': 'Farmhouse Cabinet in White'}}, 'color', shape) == 'White'


def test_source_color_does_not_guess_when_title_contains_multiple_colors():
    assert source_value({'copy': {'title': 'Black Frame with White Shade'}}, 'color', {'type': 'string'}) is None
