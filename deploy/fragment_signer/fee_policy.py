"""حدود تمدید برآورد یک فاکتور در پایانه و کارگزار خصوصی."""


def valid_storage(fee: int, storage: int | None) -> bool:
    return (
        type(fee) is int
        and fee > 0
        and (storage is None or (type(storage) is int and 0 <= storage < fee))
    )


def within_authorization(
    shown_fee: int,
    shown_storage: int | None,
    fee: int,
    storage: int | None,
    limit: int,
) -> bool:
    if (
        not valid_storage(shown_fee, shown_storage)
        or not valid_storage(fee, storage)
        or type(limit) is not int
        or max(shown_fee, fee) > limit
    ):
        return False
    if shown_storage is None or storage is None:
        # مجوزهای فاقد تفکیک هزینه، افزایش را پوشش نمی‌دهند.
        return shown_storage is storage and fee <= shown_fee
    return fee - storage <= shown_fee - shown_storage
