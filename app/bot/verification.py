"""احراز کامل. شناسه و نسخه پرونده در گفتگو می‌مانند، مدارک فقط در سرویس هویت."""

from dataclasses import dataclass, replace
from html import escape

from aiogram.types import (
    InputRichBlockBlockQuotation,
    InputRichBlockDetails,
    InputRichBlockParagraph,
    InputRichBlockTable,
    Message,
    RichBlockTableCell,
    RichTextBold,
)
from sqlalchemy.exc import SQLAlchemyError

from app import evidence, identity
from app.appearance import Message as Template
from app.bot.dialog import Dialog, rows
from app.bot.payment_views import money
from app.bot.views import View, choice, rich_text
from app.customers import TRIAL_LIMIT, CustomerAction, Customers, MembershipRequired
from app.identity import Case, Identity
from app.rules import Rules
from app.shop import ConflictError, Snapshot

STEPS = ("card", "pledge", "video", "pan")
_DIGITS = str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬")


@dataclass(frozen=True)
class Book:
    snap: Snapshot
    rules: Rules
    name: str = ""
    trial: bool = False

    def message(
        self,
        key: str,
        *,
        reason: str = "",
        correction: str | None = None,
        record: Case | None = None,
    ) -> Template:
        r = self.rules.kyc
        field = (
            self.snap.appearance.buttons["kyc_" + correction].title
            if correction in STEPS
            else ""
        )
        missing = self.snap.appearance.messages["kyc_no_limit"].plain
        return self.snap.appearance.messages["kyc_" + key].render(
            self.snap.shop_name,
            self.name,
            draft_hours=str(r.draft_hours).translate(_DIGITS),
            pending_days=str(r.pending_days).translate(_DIGITS),
            approved_hours=str(r.approved_hours).translate(_DIGITS),
            correction_days=str(r.correction_days).translate(_DIGITS),
            rejected_days=str(r.rejected_days).translate(_DIGITS),
            phone_limit=money(self.rules.phone_limit, self.snap.appearance)
            if self.rules.phone_limit
            else missing,
            full_limit=money(self.rules.full_limit, self.snap.appearance)
            if self.rules.full_limit
            else missing,
            reason=reason,
            field=field,
            case_id=f"K-{record.id}" if record else "",
            suffix=(record.suffix or "").translate(_DIGITS) if record else "",
        )

    def buttons(self, v: View, *keys: str) -> None:
        a = self.snap.appearance
        for line in rows(a, [k for k in keys if a.buttons[k].visible]):
            v.keys.append([choice(a.buttons[k], k) for k in line])

    def page(self, key: str, record: Case | None = None) -> View:
        v = _view(
            self.message(
                "trial" if self.trial and key in {"intro", "review"} else key,
                record=record,
                reason=record.reason if record else "",
                correction=record.correction if record else None,
            )
        )
        if key == "intro":
            if not self.trial:
                _append(v, self.message("privacy"), details=True)
                _safety(v, self.message("consent"))
            self.buttons(v, "kyc_start")
            self.buttons(v, "back")
        elif key == "resume":
            self.buttons(v, "kyc_resume")
            self.buttons(v, "cancel")
            self.buttons(v, "kyc_account")
        elif key == "discard":
            self.buttons(v, "kyc_discard")
            self.buttons(v, "back")
        elif key == "edit":
            self.buttons(v, *("kyc_" + k for k in STEPS))
            self.buttons(v, "back")
        elif key == "review" and record:
            a = self.snap.appearance
            values = [
                (
                    a.buttons["kyc_" + k].title,
                    self.message("ending", record=record)
                    if k == "pan"
                    else self.message("received"),
                )
                for k in STEPS
            ]
            assert v.blocks is not None
            v.blocks.insert(
                1,
                InputRichBlockTable(
                    cells=[
                        [
                            RichBlockTableCell(
                                align="left",
                                valign="middle",
                                text=rich_text(value.html),
                            ),
                            RichBlockTableCell(
                                align="right", valign="middle", text=label
                            ),
                        ]
                        for label, value in values
                    ]
                ),
            )
            for label, value in values:
                v.text += "\n" + escape(label) + "  " + value.html
                v.plain += "\n" + label + "  " + value.plain
            if self.trial:
                self.buttons(v, "kyc_edit")
            else:
                self.buttons(v, "kyc_submit", "kyc_edit")
            self.draft_keys(v)
        else:
            actions = {
                "rejected": "kyc_again",
                "expired": "kyc_restart",
                "correction": "kyc_fix",
                "unknown": "kyc_check",
                "save_error": "kyc_check",
            }
            if key in actions:
                self.buttons(v, actions[key])
            self.buttons(v, "kyc_account")
        return v

    def draft_keys(self, v: View) -> None:
        self.buttons(v, "kyc_pause")
        self.buttons(v, "back", "cancel")

    def form(
        self,
        kind: str,
        *,
        fix: bool = False,
        error: bool = False,
        record: Case | None = None,
    ) -> View:
        key = kind
        if error:
            key = "bad_" + ("photo" if kind in {"card", "pledge"} else kind)
        v = _view(self.message(key))
        if kind == "pledge":
            _append(
                v,
                record.pledge.render(self.snap.shop_name, self.name)
                if record and record.pledge
                else self.message("pledge_text"),
                quote=True,
            )
            _append(v, self.message("proof"))
        elif kind == "video":
            _append(v, self.message("statement"), quote=True)
        if kind in {"card", "video"}:
            _safety(v, self.message("cover_card"))
        if kind in {"pledge", "video"}:
            _safety(v, self.message("cover_id"))
        _safety(v, self.message("bank_warning"))
        if fix:
            self.buttons(v, "back")
        else:
            self.draft_keys(v)
        return v


def _view(m: Template) -> View:
    return View(m.html, plain=m.plain)


def _append(
    v: View, m: Template, *, details: bool = False, quote: bool = False
) -> None:
    assert v.blocks is not None
    v.text += "\n" + ("<blockquote>" + m.html + "</blockquote>" if quote else m.html)
    v.plain += "\n" + m.plain
    title, _, body = m.html.partition("\n")
    if details and body and title.count("<") == 2 * title.count("</"):
        v.blocks.append(
            InputRichBlockDetails(
                summary=rich_text(title),
                blocks=[InputRichBlockParagraph(text=rich_text(body))],
            )
        )
    elif quote:
        v.blocks.append(
            InputRichBlockBlockQuotation(
                blocks=[InputRichBlockParagraph(text=rich_text(m.html))]
            )
        )
    else:
        v.blocks.append(InputRichBlockParagraph(text=rich_text(m.html)))


def _safety(v: View, text: Template) -> None:
    assert v.blocks is not None
    v.blocks.append(
        InputRichBlockParagraph(text=RichTextBold(text=rich_text(text.html)))
    )
    v.text += "\n<b>" + text.html + "</b>"
    v.plain += "\n" + text.plain


def decision_view(
    snap: Snapshot,
    rules: Rules,
    state: str,
    reason: str = "",
    correction: str | None = None,
) -> View:
    if state not in {"approved", "correction", "rejected", "expired"}:
        raise ValueError("Invalid decision")
    return _view(Book(snap, rules).message(state, reason=reason, correction=correction))


def enabled(action: CustomerAction, service: Identity | None) -> bool:
    rules = action.policy.rules
    return bool(
        service and action.profile.eligible and rules.phone_limit and rules.full_limit
    )


def _matches(d: Dialog, c: Case | None) -> bool:
    return c is not None and (d.case_id, d.case_revision) == (c.id, c.revision)


def _bind(d: Dialog, c: Case | None) -> None:
    d.case_id = c.id if c else 0
    d.case_revision = c.revision if c else -1


def _next(c: Case) -> str:
    return next((k for k in STEPS if k in c.missing), "review")


def _status(c: Case | None) -> str:
    if c is None or c.state == "cancelled":
        return "intro"
    return "resume" if c.state == "draft" else c.state


def _page(
    book: Book, d: Dialog, c: Case | None, stage: str, *, error: bool = False
) -> View:
    _bind(d, c)
    d.case_step = stage
    # Keep the edit origin only inside its form or the discard prompt over it.
    if stage not in STEPS and stage != "discard":
        d.case_editing = False
    if stage != "discard":
        d.case_return = ""
    if c and stage != "off" and (stage != "intro" or c.state == "draft"):
        book = replace(book, rules=book.rules.model_copy(update={"kyc": c.policy}))
    if stage in STEPS:
        return book.form(
            stage, fix=bool(c and c.state == "correction"), error=error, record=c
        )
    return book.page(stage, c)


def _move(d: Dialog, c: Case | None, cmd: str) -> str:
    """Navigation only. A change in the case always wins over a stale screen."""
    if cmd in {"upgrade", "kyc_status", "kyc_check"} or not _matches(d, c):
        if cmd in {"kyc_again", "kyc_restart"}:
            return "intro"
        return _status(c)
    assert c
    if cmd in {"kyc_again", "kyc_restart"} and c.state in {"rejected", "expired"}:
        return "intro"
    if c.state == "correction" and c.correction in STEPS and cmd == "kyc_fix":
        return c.correction
    if c.state != "draft":
        return _status(c)
    if cmd == "kyc_resume":
        return _next(c)
    if cmd == "kyc_pause":
        return "resume"
    if cmd == "kyc_edit" and not c.missing:
        return "edit"
    if cmd == "cancel":
        d.case_return = d.case_step
        return "discard"
    if cmd == "back":
        if d.case_step == "discard":
            return d.case_return
        if d.case_step == "edit":
            return "review"
        if d.case_step == "review":
            return "pan"
        if d.case_step in STEPS:
            if d.case_editing:
                return "edit"
            idx = STEPS.index(d.case_step)
            return STEPS[idx - 1] if idx else "intro"
    if cmd.startswith("kyc_") and cmd[4:] in STEPS and not c.missing:
        d.case_editing = True
        return cmd[4:]
    return _status(c)


def _valid_source(msg: Message) -> bool:
    return not any(
        (
            msg.caption is not None,
            msg.caption_entities,
            msg.forward_origin,
            msg.forward_date,
            msg.is_automatic_forward,
            msg.business_connection_id,
            msg.via_bot,
            msg.edit_date,
            msg.media_group_id,
        )
    )


async def handle(
    customers: Customers,
    service: Identity | None,
    actor: int,
    name: str,
    d: Dialog,
    snap: Snapshot,
    cmd: str,
    msg: Message | None,
) -> View:
    """Never download from Telegram with a database connection held."""
    kind = d.case_step
    async with customers.action(actor) as action:
        rules = action.policy.rules
        if action.profile.trial:
            rules = rules.model_copy(update={"phone_limit": TRIAL_LIMIT})
        book = Book(snap, rules, name, trial=action.profile.trial)
        changed = d.policy_revision != action.policy.revision
        d.policy_revision = action.policy.revision
        if not service or not enabled(action, service):
            return _page(book, d, None, "off")
        c = await identity.current(action)
        if c and c.state == "approved" and not action.profile.full_at:
            return _page(book, d, None, "off")
        if action.profile.full_at:
            return _page(
                book, d, c, "approved" if c and c.state == "approved" else "off"
            )
        if cmd == "kyc_start" and kind == "intro":
            if changed:
                return _page(book, d, c, "intro")
            if c is not None and (
                not _matches(d, c)
                or c.state not in {"draft", "cancelled", "expired", "rejected"}
            ):
                return _page(book, d, c, _status(c))
            c = await service.begin(action)
            return _page(book, d, c, _next(c) if c.state == "draft" else _status(c))
        if c and _matches(d, c) and c.state == "draft":
            if cmd == "kyc_submit" and kind == "review" and not c.missing:
                if book.trial:
                    return _page(book, d, c, "review")
                c = await service.submit(action, c.id, c.revision)
                return _page(book, d, c, _status(c))
            if cmd == "kyc_discard" and kind == "discard":
                c = await service.cancel(action, c.id, c.revision)
                return _page(book, d, c, c.state)
        if (
            msg is None
            or kind not in STEPS
            or not c
            or not _matches(d, c)
            or not (
                c.state == "draft" or (c.state == "correction" and kind == c.correction)
            )
        ):
            return _page(book, d, c, _move(d, c, cmd))
    try:
        if not _valid_source(msg):
            raise ValueError
        data: bytes | str
        if kind == "pan":
            data = evidence.normalize_pan(msg.text or "")
        else:
            try:
                data = await evidence.download(customers.bot, msg, kind)
            except OSError:
                # The request never reached save. It is safe to request this file again.
                return _page(book, d, c, kind, error=True)
        async with customers.action(actor) as action:
            if not enabled(action, service):
                return _page(book, d, c, "off")
            c = await service.save(action, c.id, c.revision, kind, data, msg.message_id)
            return _page(book, d, c, _next(c) if c.state == "draft" else _status(c))
    except ValueError:
        return _page(book, d, c, kind, error=True)


async def process(
    customers: Customers,
    service: Identity | None,
    actor: int,
    name: str,
    d: Dialog,
    snap: Snapshot,
    cmd: str,
    msg: Message | None,
) -> View:
    try:
        return await handle(customers, service, actor, name, d, snap, cmd, msg)
    except MembershipRequired:
        raise
    except (ConflictError, PermissionError, ValueError, SQLAlchemyError, OSError):
        # A failed commit may already have succeeded. Offer a status read only.
        d.case_step = "save_error" if msg else "unknown"
        v = _view(
            snap.appearance.messages["kyc_" + d.case_step].render(snap.shop_name, name)
        )
        v.keys = [
            [choice(snap.appearance.buttons[k], k)]
            for k in ("kyc_check", "kyc_account")
            if snap.appearance.buttons[k].visible
        ]
        return v
