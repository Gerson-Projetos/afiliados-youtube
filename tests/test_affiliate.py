from __future__ import annotations

from app.config import Settings
from app.services.affiliate import AffiliateConverter, clean_url, generate_external_hash


def test_clean_url_strips_tracking_and_canonicalizes_amazon() -> None:
    dirty = (
        "https://www.amazon.com.br/SSD-Kingston-NV2-1TB/dp/B0BBWH1R8H/ref=sr_1_1"
        "?tag=terceiro-20&utm_source=telegram&utm_medium=social&fbclid=abc123&psc=1"
    )
    cleaned = clean_url(dirty)
    assert cleaned == "https://www.amazon.com.br/dp/B0BBWH1R8H"


def test_external_hash_matches_dirty_and_clean_amazon_urls() -> None:
    url_a = "https://www.amazon.com.br/Placa-Video-RTX/dp/B0C1234567/ref=ox_sc_act?tag=outro-20&utm_campaign=x"
    url_b = "https://www.amazon.com.br/dp/B0C1234567?fbclid=xyz999"
    assert generate_external_hash(url_a, "RTX 4060") == generate_external_hash(url_b, "RTX 4060 Ti")


def test_amazon_affiliate_tag_injection() -> None:
    settings = Settings(amazon_affiliate_tag="canalhardware-20")
    converter = AffiliateConverter(settings)

    dirty = "https://www.amazon.com.br/Monitor-LG/dp/B09G9FPHY6?tag=antigo-20&utm_source=x"
    converted = converter.convert(dirty)
    assert converted == "https://www.amazon.com.br/dp/B09G9FPHY6?tag=canalhardware-20"


def test_mercadolivre_and_shopee_placeholders() -> None:
    settings = Settings(amazon_affiliate_tag="canalhardware-20")
    converter = AffiliateConverter(settings)

    ml_url = "https://produto.mercadolivre.com.br/MLB-123456789?matt_tool=999&utm_source=promo"
    assert converter.convert(ml_url) == "https://produto.mercadolivre.com.br/MLB-123456789"

    shopee_url = "https://shopee.com.br/Mouse-Gamer-i.123.456?af_siteid=99&utm_medium=cpc"
    assert converter.convert(shopee_url) == "https://shopee.com.br/Mouse-Gamer-i.123.456"
