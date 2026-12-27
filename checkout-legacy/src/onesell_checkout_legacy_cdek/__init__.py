"""Historical seller, tariff and shipment compatibility over the pinned CDEK client."""
from onesell_connector_cdek import CdekClient, CdekError
from pydantic import ValidationError

from . import carriage, forms


class CdekLegacy:
    def manifest(self):
        return {
            "contract": "checkout-legacy/v1", "kind": "shipping", "adapter_id": "cdek",
            "adapter_version": "0.1.0.dev4", "native_distribution": "onesell-connector-cdek",
            "native_version": "0.2.1", "revision": "0.1.47",
        }

    parse_operator_settings = staticmethod(forms.OperatorCdekSettings.model_validate)
    parse_write = staticmethod(forms.CdekWrite.model_validate)
    parse_settings = staticmethod(forms.CdekSettings.model_validate)
    packages = staticmethod(carriage.packages)
    format_dispatch = staticmethod(carriage.format_dispatch)
    prepare_order = staticmethod(carriage.prepare_order)
    pickup_selection = staticmethod(carriage.pickup_selection)
    observe_shipment = staticmethod(carriage.observe_shipment)
    stage_advances = staticmethod(carriage.stage_advances)
    is_terminal = staticmethod(carriage.is_terminal)
    can_cancel = staticmethod(carriage.can_cancel)
    can_label = staticmethod(carriage.can_label)
    cancellation_complete = staticmethod(carriage.cancellation_complete)
    project_order_shipping = staticmethod(carriage.project_order_shipping)

    def offer_ids(self, settings):
        return tuple(sorted(settings.packages))

    def public_settings(self, settings):
        return settings.model_dump(
            include={"origin_city_code", "tariff_code", "shipment_point", "origin_address", "cities", "packages"},
            exclude_none=True,
        )

    def make_client(self, settings, credentials, *, return_url=None, transport=None):
        credentials = forms.CdekCredentials.model_validate(credentials)
        return CdekClient(credentials.client_id.get_secret_value(),
                          credentials.client_secret.get_secret_value(), transport=transport)

    def check(self, client, settings):
        try:
            client.quote(origin_city_code=settings.origin_city_code, destination_city_code=settings.cities[0].code,
                         tariff_code=settings.tariff_code, packages=[next(iter(settings.packages.values())).model_dump()])
        except ValueError as error:
            codes = {"cdek_auth_error", "cdek_no_points", "cdek_no_tariff"}
            return "rejected" if str(error) in codes else "unavailable"
        return "verified"

    def quote(self, client, settings, city_code, packages):
        try:
            result = client.quote(origin_city_code=settings.origin_city_code, destination_city_code=city_code,
                                  tariff_code=settings.tariff_code, packages=packages)
        except CdekError as error:
            if str(error) in ("cdek_no_points", "cdek_no_tariff", "cdek_invalid_packages",
                              "cdek_invalid_city", "cdek_invalid_tariff"):
                raise ValueError("shipping_tariff_unavailable") from None
            raise ValueError("shipping_provider_unavailable") from None
        try:
            return carriage.quote_snapshot(result, settings)
        except ValidationError:
            raise ValueError("shipping_provider_unavailable") from None


def factory():
    return CdekLegacy()
