"""اجزای مشترک شبیه‌ساز آزمایشی. هیچ شناسه یا کلید کیف واقعی اینجا نیست."""

from dataclasses import dataclass
from uuid import UUID

from app.ton_deposits import TestWallet
from app.ton_sales import TrialSales

SALE_WALLET = UUID("176692d3-5a37-46ee-a210-b8e403fde34d")
DEPOSIT_WALLET = UUID("915dc04b-b00d-42cf-8d52-8694fe046825")


@dataclass(frozen=True, repr=False)
class TonRuntime:
    sales: TrialSales
    receiver: TestWallet
    fee_nano: int
