def rejected(response, status, code):
    assert response.status_code == status, (
        f"{response.status_code} != {status} ({code}) {response.text}"
    )
    assert response.json() == {"error": code}


def empty_shop(sql):
    assert sql("SELECT stock FROM inventory WHERE id=1") == [(5,)]
    assert sql("SELECT COUNT(*) FROM orders") == [(0,)]
    assert sql("SELECT COUNT(*) FROM ledger") == [(0,)]
