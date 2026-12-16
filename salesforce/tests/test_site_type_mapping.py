"""Tests for Site_Type__c mapping from classifier output and registry labels."""

from salesforce.site_type_mapping import (
    is_sales_tower_type,
    map_site_type_for_upload,
    normalize_tower_subtype,
    site_type_from_db_asset_type,
)


def test_is_sales_tower_type():
    assert is_sales_tower_type("Monopole")
    assert is_sales_tower_type("Self Support / Lattice Tower")
    assert not is_sales_tower_type("Rooftop")
    assert not is_sales_tower_type("")
    assert not is_sales_tower_type(None)


def test_normalize_tower_subtype_aliases():
    assert normalize_tower_subtype("self-support") == "self_support"
    assert normalize_tower_subtype("lattice") == "self_support"


def test_map_tower_subtype_to_salesforce():
    assert map_site_type_for_upload(
        {"site_type": "tower", "tower_subtype": "monopole"}
    ) == "Monopole"
    assert map_site_type_for_upload(
        {"site_type": "tower", "tower_subtype": "guyed"}
    ) == "Guyed Tower"
    assert map_site_type_for_upload(
        {"site_type": "tower", "tower_subtype": "stealth"}
    ) == "Stealth"


def test_map_rooftop_requires_cell_equipment():
    assert (
        map_site_type_for_upload(
            {"site_type": "rooftop", "cell_equipment": True}
        )
        == "Rooftop"
    )
    assert map_site_type_for_upload({"site_type": "rooftop"}) == ""
    assert (
        map_site_type_for_upload(
            {"site_type": "rooftop", "cell_equipment": False}
        )
        == ""
    )


def test_map_unknown_and_picklist_fallbacks():
    assert map_site_type_for_upload({"site_type": "tower"}) == "Self Support / Lattice Tower"
    assert (
        map_site_type_for_upload({"site_type": "tower", "tower_subtype": "unclear"})
        == "Self Support / Lattice Tower"
    )
    assert map_site_type_for_upload({"site_type": "other"}) == "Equipment Only"
    assert map_site_type_for_upload({"site_type": "Monopole"}) == "Monopole"
    assert map_site_type_for_upload({"site_type": "nonsense"}) == ""
    assert map_site_type_for_upload(None) == ""
    assert map_site_type_for_upload(explicit_site_type="DAS") == "DAS"


def test_db_asset_type_maps_to_sf():
    assert site_type_from_db_asset_type("Monopole") == "Monopole"
    assert site_type_from_db_asset_type("lattice") == "Self Support / Lattice Tower"
    assert site_type_from_db_asset_type("REG") == "Self Support / Lattice Tower"
    assert site_type_from_db_asset_type("") == "Self Support / Lattice Tower"
    assert site_type_from_db_asset_type("guyed") == "Guyed Tower"
