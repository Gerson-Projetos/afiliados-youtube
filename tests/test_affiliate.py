from __future__ import annotations

import pytest

from app.config import Settings
from app.services.affiliate import (
    AffiliateConverter,
    DisallowedStoreURLError,
    clean_url,
    generate_external_hash,
)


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


def test_mercadolivre_clean_and_optional_params() -> None:
    settings_clean = Settings(amazon_affiliate_tag="canalhardware-20")
    converter_clean = AffiliateConverter(settings_clean)

    ml_url = (
        "https://produto.mercadolivre.com.br/MLB-123456789-ssd-nvme-_JM"
        "?matt_tool=999&matt_word=terceiro&utm_source=promo&pdp_filters=x#wid=123"
    )
    assert (
        converter_clean.convert(ml_url)
        == "https://produto.mercadolivre.com.br/MLB-123456789-ssd-nvme-_JM"
    )

    settings_ml = Settings(
        amazon_affiliate_tag="canalhardware-20",
        mercadolivre_matt_tool="12345",
        mercadolivre_matt_word="meucanal",
    )
    converter_ml = AffiliateConverter(settings_ml)
    assert (
        converter_ml.convert(ml_url)
        == "https://produto.mercadolivre.com.br/MLB-123456789-ssd-nvme-_JM?matt_tool=12345&matt_word=meucanal"
    )


@pytest.mark.parametrize(
    "disallowed_url",
    [
        "https://canaltech.com.br/ofertas/ssd-em-promocao-123/",
        "https://tecnoblog.net/achados/monitor-gamer/",
        "https://www.kabum.com.br/produto/12345",
        "https://shopee.com.br/Mouse-Gamer-i.123.456",
        "https://www.magazineluiza.com.br/ssd/p/999/",
        "https://amzn.to/3unresolved",
        "https://meli.la/2unresolved",
        "https://www.amazon.com.br/megaofertaprime?language=pt_BR",
        "https://www.mercadolivre.com.br/ofertas",
    ],
)
def test_affiliate_converter_blocks_blogs_disallowed_stores_and_unresolved_shortlinks(
    disallowed_url: str,
) -> None:
    settings = Settings(amazon_affiliate_tag="canalhardware-20")
    converter = AffiliateConverter(settings)

    with pytest.raises(DisallowedStoreURLError):
        converter.convert(disallowed_url)
