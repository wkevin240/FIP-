from app.api.v1.router import api_router


def test_organization_functional_currency_routes_are_registered() -> None:
    paths = {
        (route.path, tuple(sorted(route.methods or ())))
        for route in api_router.routes
    }

    assert (
        "/accounting/organization-settings/functional-currency",
        ("GET",),
    ) in paths
    assert (
        "/accounting/organization-settings/functional-currency",
        ("PUT",),
    ) in paths
