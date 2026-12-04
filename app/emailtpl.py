"""Email templates: black / gold / white, HTML plus plain text. Every value is HTML-escaped."""
from html import escape as e

from . import config

GOLD, INK = "#d4af37", "#0a0a0a"


def naira(kobo):
    k = int(kobo)
    return "₦" + (f"{k // 100:,}" if k % 100 == 0 else f"{k / 100:,.2f}")


def _layout(title, intro, rows=None, button=None, note=None):
    rows_html = ""
    if rows:
        rows_html = ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:18px 0;'
                     'border-top:1px solid #e6e3d8">' + "".join(
            f'<tr><td style="padding:9px 0;color:#6b6b66;font-size:14px;border-bottom:1px solid #e6e3d8">{e(k)}</td>'
            f'<td style="padding:9px 0;text-align:right;font-weight:700;font-size:14px;border-bottom:1px solid #e6e3d8">{e(str(v))}</td></tr>'
            for k, v in rows) + "</table>")
    btn = ""
    if button:
        btn = (f'<p style="margin:24px 0"><a href="{e(button[1], quote=True)}" style="background:{GOLD};color:#111;text-decoration:none;'
               f'font-weight:700;padding:13px 26px;border-radius:999px;display:inline-block">{e(button[0])}</a></p>')
    note_html = f'<p style="color:#6b6b66;font-size:13px;margin:18px 0 0">{e(note)}</p>' if note else ""
    paras = "".join(f'<p style="margin:0 0 12px;font-size:15px;line-height:1.55">{e(p)}</p>' for p in intro)
    name = e(config.MAIL_FROM_NAME)
    html = (f'<!doctype html><html><body style="margin:0;background:#f3f1ea;font-family:Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#111">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center" style="padding:24px 12px">'
            f'<table role="presentation" width="560" cellpadding="0" cellspacing="0" style="max-width:560px;width:100%;background:#fff;border-radius:14px;overflow:hidden">'
            f'<tr><td style="background:{INK};padding:20px 28px;border-bottom:3px solid {GOLD}">'
            f'<span style="color:{GOLD};font-weight:800;letter-spacing:.08em;font-size:16px;text-transform:uppercase">{name}</span></td></tr>'
            f'<tr><td style="padding:28px"><h1 style="margin:0 0 14px;font-size:22px;line-height:1.25">{e(title)}</h1>{paras}{rows_html}{btn}{note_html}</td></tr>'
            f'<tr><td style="background:#faf9f4;padding:16px 28px;color:#8a8a84;font-size:12px">'
            f'{name} · 18+ only · Play responsibly. This is an automated message, please do not reply.</td></tr>'
            f'</table></td></tr></table></body></html>')
    lines = [title, ""] + list(intro) + [""]
    if rows:
        lines += [f"{k}: {v}" for k, v in rows] + [""]
    if button:
        lines += [f"{button[0]}: {button[1]}", ""]
    if note:
        lines += [note, ""]
    lines += [f"{config.MAIL_FROM_NAME} · 18+ only · Play responsibly."]
    return html, "\n".join(lines)


def _first(name):
    return (name or "there").split()[0]


WITHDRAWAL_STAGES = {
    "pending_approval": ("Withdrawal request received", "We've received your withdrawal request. It is waiting for approval, and we'll email you again when it moves."),
    "processing": ("Withdrawal on its way", "Your withdrawal has been approved and sent to your bank. It usually arrives within minutes, but can take longer."),
    "success": ("Withdrawal paid", "Your withdrawal has been paid to your bank account."),
    "declined": ("Withdrawal declined", "Your withdrawal request was declined and the money has been returned to your wallet."),
    "failed": ("Withdrawal failed", "Your withdrawal could not be completed and the money has been returned to your wallet. You can try again."),
}


def render(kind, **v):
    app = config.APP_URL
    if kind == "welcome":
        t = f"Welcome to {config.MAIL_FROM_NAME}, {_first(v['name'])}"
        return (t,) + _layout(t, ["Your account is ready. Back your club, and when they win, you play football trivia for the pot.",
                                  "Add money to your wallet, pick a match, and stake on your team."], button=("Join a pot", app + "/#/"),
                              note="You must be 18 or older. Please play responsibly.")
    if kind == "deposit":
        t = "Deposit received"
        return (t,) + _layout(t, [f"Hi {_first(v['name'])}, your deposit was successful and is now in your wallet."],
                              [("Amount", naira(v["amount_kobo"])), ("Reference", v["reference"])], ("Open my wallet", app + "/#/wallet"))
    if kind == "withdrawal":
        t, msg = WITHDRAWAL_STAGES[v["stage"]]
        return (t,) + _layout(t, [f"Hi {_first(v['name'])}, " + msg[0].lower() + msg[1:]],
                              [("Amount", naira(v["amount_kobo"])), ("Reference", v["reference"])], ("Open my wallet", app + "/#/wallet"))
    if kind == "trivia_soon":
        t = f"Trivia starts in {v['minutes']} minutes"
        return (t,) + _layout(t, [f"Hi {_first(v['name'])}, the trivia for {v['home']} v {v['away']} is about to begin and you're in.",
                                  "Be ready: the fastest correct answer wins each round."], [("Match", f"{v['home']} v {v['away']}")],
                              ("Play now", f"{app}/#/match/{int(v['match_id'])}"), "You can turn these reminders off in your profile.")
    if kind == "prize_won":
        t = "You won a prize!"
        return (t,) + _layout(t, [f"Congratulations {_first(v['name'])}! You answered fastest in round {v['round_no']} of {v['home']} v {v['away']}.",
                                  "The prize has been added to your wallet."],
                              [("Prize", naira(v["amount_kobo"])), ("Round", v["round_no"]), ("Match", f"{v['home']} v {v['away']}")],
                              ("Open my wallet", app + "/#/wallet"))
    if kind == "password_reset":
        t = "Reset your password"
        return (t,) + _layout(t, [f"Hi {_first(v['name'])}, we received a request to reset your password.",
                                  f"This link works once and expires in {v['minutes']} minutes."], button=("Choose a new password", v["link"]),
                              note="If you didn't ask for this, ignore this email. Your password stays the same.")
    if kind == "password_changed":
        t = "Your password was changed"
        return (t,) + _layout(t, [f"Hi {_first(v['name'])}, your password was just changed and you've been signed out of other devices.",
                                  "If this wasn't you, reset your password straight away and contact us."], button=("Reset password", app + "/#/forgot"))
    if kind == "test":
        t = "Test email"
        return (t,) + _layout(t, ["If you can read this, your Google email settings work."])
    raise ValueError("Unknown email kind " + kind)
