# 1sell · CDEK 0.2.1

[MIT license](LICENSE) · Python 3.11+ · [Русский](README.ru.md)

Test client for prepaid CDEK shipments. Each quote uses OAuth client credentials, a city-to-city
tariff calculation and, for pickup, the destination directory. The HTTPS host is fixed
to `api.edu.cdek.ru`. Shipment creation and cancellation write to the sandbox.

## Install and test

Run in this directory in a fresh virtual environment. The test suite uses
`httpx.MockTransport` and synthetic data. No provider account is needed.

```sh
python -m pip install '.[test]'
python -m pytest -q
```

## Usage

Pass sandbox credentials from your application's secret store. Calling this function
without a mock transport contacts the test provider. Keep credentials, HTTP headers
and raw responses out of logs.

```python
from onesell_connector_cdek import CdekClient, CdekError

def estimate(client_id, client_secret, *, transport=None):
    client = CdekClient(client_id, client_secret, transport=transport)
    return client.quote(
        origin_city_code=270,
        destination_city_code=44,
        tariff_code=136,
        packages=[{"weight": 500, "length": 22, "width": 19, "height": 8}],
    )
```

Synthetic result for one eligible point

```json
{"fee":"312.40","currency":"RUB","min_days":2,"max_days":4,"points":[{"code":"EX1","address":"Sample 1"}]}
```

- Supply positive integer CDEK city codes and 1–100 parcels. Each parcel has exactly
  four positive integers, weight in grams and dimensions in centimetres.
- Pickup rates are 136 (warehouse to warehouse) and 138 (door to warehouse).
  The fee uses total cost if present, otherwise delivery cost. Times are working days.
- The directory request filters by city, PVZ type and handout service. The client
  drops explicitly inactive or non-handout points and checks reported weight limits
  against combined parcel weight. If service flags are omitted it relies on the filtered
  directory. Opening hours and availability at handover need separate confirmation.
- `CdekError` exposes a code only, including `cdek_no_points` when no point qualifies.
  A timeout or network failure, or a 502, 503 or 504 without Retry-After, permits one
  retry for each lookup. Authentication is never retried. The timeout is three seconds
  per network operation. Redirects and environment proxy settings are disabled.

## Prepaid shipments

| Tariff | Origin argument | Destination argument |
| --- | --- | --- |
| 136 | `shipment_point` | `delivery_point` |
| 137 | `shipment_point` | `destination_address` |
| 138 | `origin_address` | `delivery_point` |
| 139 | `origin_address` | `destination_address` |

For door delivery the quote returns an empty `points` list. Bind each point to the quoted
city before dispatch. Example parameters for `client.create_shipment(**params)`

```python
params = dict(
    order_number="tenant_a_opaque", tariff_code=137,
    origin_city_code=10, destination_city_code=20,
    shipment_point="TEST1", destination_address="Example 1",
    recipient_name="Example", recipient_phone="+70000000000",
    packages=[{
        "weight": 500, "length": 22, "width": 19, "height": 8,
        "items": [{"ware_key": "SKU1", "name": "Sample", "weight": 200,
                   "amount": 2, "cost": "730.00"}],
    }],
)
```

- Require verified payment and merchant authorization. Use one client per profile.
  Before calling the method, atomically claim the dispatch in durable storage
  with a unique, opaque, tenant-scoped reference. Reserve it across retries and
  restarts. Never reuse the same reference for different terms.
- Persist the result fields `order_number`, `shipment_id`, `cdek_number`, `status`.
  Creation returns PENDING. After an uncertain response, use only
  `fetch_shipment(order_number=..., shipment_id=...)`. Omit the UUID if unknown.
  UNKNOWN and temporary errors require reconciliation. A missing record cannot
  prove non-creation. A per-instance lock only protects calls on that client.
- Use the same verified order number and shipment UUID for `request_label` and
  `cancel_shipment`. Store the returned label UUID, then use `fetch_label` with
  both shipment arguments and `label_id`. It returns None while pending, then PDF
  bytes. Treat these bytes as sensitive and untrusted. Restrict access to the
  correct merchant, serve as an attachment, and do not log the content.
- Cancellation is limited to CREATED and ACCEPTED. Persist the attempt before
  calling, then reconcile CANCEL_PENDING or lost responses by reading the shipment.
  Confirm removal only on REMOVED or DELETED. Unknown status codes are never
  proof of payment, delivery or cancellation.

## References

CDEK SDK · [OAuth](https://github.com/cdek-it/sdk2.0/blob/master/src/Http/Api.php)
· [Tariff](https://github.com/cdek-it/sdk2.0/blob/master/src/Dto/Tariff.php)
· [Offices](https://github.com/cdek-it/sdk2.0/blob/master/src/Actions/Offices.php)
· [Pickup points](https://github.com/cdek-it/sdk2.0/blob/master/src/Dto/PickupPoint.php)

· [Orders](https://github.com/cdek-it/sdk2.0/blob/master/src/Actions/Orders.php)
· [Order fields](https://github.com/cdek-it/sdk2.0/blob/master/src/BaseTypes/Order.php)
· [Barcodes](https://github.com/cdek-it/sdk2.0/blob/master/src/Actions/Barcodes.php)
· [Lookup by merchant reference](https://web-tolk.ru/dev/biblioteki/wt-cdek-library-for-joomla-developers/documentation/wt-cdek-entities-orders)
· [Barcode response](https://openintegrations.dev/docs/CDEK/Order-management/Get-barcode/)

## Install from a release

Download the wheel, source archive (`.tar.gz`) and `SHA256SUMS` from [v0.2.1](https://github.com/msrv-1sell/1sell-connector-cdek/releases/tag/v0.2.1) into an empty directory. Activate a fresh virtual environment and run the commands below there. Installing third-party dependencies requires a package index or a local wheel directory.

```sh
sha256sum --check SHA256SUMS && python -m pip install ./onesell_connector_cdek-0.2.1-py3-none-any.whl
python -m pip check
```

### Checkout adapter

Build the separate `onesell-checkout-cdek` distribution from `checkout-adapter/`. It co-installs with the original `onesell-connector-cdek==0.2.1` distribution and uses its verified sandbox client. The sandbox package exposes `cdek` under `onesell.checkout.shipping.v1`. Its profile maps exact locality labels to CDEK city codes. It converts server-prepared parcel sizes to centimeters, checks the original quote and profile, and reads shipments by their original sender reference. For shipment creation the platform supplies the saved item names, amounts, and unit masses. A print job is an explicit write. Reading a label uses the saved print job ID, checks that the print job belongs to the shipment, and reads its PDF from the fixed sandbox API. The optional async capabilities in checkout adapter 0.3.0.dev4 require the corresponding Core reservation and readback contract. A print job with a lost response and no provider reference remains unknown. Cancellation can be reconciled by reading the original shipment.

### Historical Core 0.1.47 checkout

Build `onesell-checkout-legacy-cdek` from `checkout-legacy/`. The separate wheel uses the exact native 0.2.1 distribution and exposes the `cdek` port in `onesell.checkout.legacy.shipping.v1`. The installation must pin both distributions and map the stored `cdek` provider ID to this port. The port validates historical seller settings, applies the saved tariff and reads tracking and labels for the original carrier records. Core retains the shipment and print job references.
