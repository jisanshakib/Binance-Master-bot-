"""UTC + Asia/Dhaka formatting, money formatting, and 5 distinct event templates (§4)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from html import escape as _html_escape
from typing import Any
from zoneinfo import ZoneInfo

from bot.i18n import normalize_lang, t

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
TELEGRAM_MAX_LEN = 4096


def escape(text: str) -> str:
    """Escape HTML special characters for Telegram ParseMode.HTML (keep apostrophes readable)."""
    return _html_escape(text, quote=False)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_utc_dhaka(dt: datetime | None, lang: str = "en") -> str:
    """Format timestamp showing BOTH UTC and Asia/Dhaka (§0.4).

    Example: "2026-12-10 10:00 UTC / 16:00 Dhaka"
    If the Dhaka calendar date differs from UTC, includes the Dhaka date too.
    """
    if dt is None:
        return t(lang, "not_published")
    utc_dt = ensure_utc(dt)
    dhaka_dt = utc_dt.astimezone(DHAKA_TZ)
    utc_str = utc_dt.strftime("%Y-%m-%d %H:%M UTC")
    if utc_dt.date() == dhaka_dt.date():
        dhaka_str = dhaka_dt.strftime("%H:%M Dhaka")
    else:
        dhaka_str = dhaka_dt.strftime("%Y-%m-%d %H:%M Dhaka")
    return f"{utc_str} / {dhaka_str}"


def format_dhaka_only(dt: datetime | None, lang: str = "en") -> str:
    if dt is None:
        return t(lang, "not_published")
    dhaka_dt = ensure_utc(dt).astimezone(DHAKA_TZ)
    return dhaka_dt.strftime("%Y-%m-%d %H:%M Dhaka")


def format_short_date(dt: datetime | None) -> str:
    if dt is None:
        return "?"
    utc_dt = ensure_utc(dt)
    return utc_dt.strftime("%d %b").lstrip("0")


def format_decimal(value: Decimal | int | float | str | None, max_decimals: int = 6) -> str:
    if value is None:
        return ""
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    quant = Decimal(10) ** (-max_decimals)
    if dec == dec.to_integral_value():
        return f"{int(dec):,}"
    normalized = dec.quantize(quant).normalize()
    s = format(normalized, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        return f"{int(whole):,}.{frac}"
    return f"{int(s):,}"


def format_money(amount: Decimal | int | float | str | None, token: str | None, lang: str = "en") -> str:
    """Always keep the token symbol with the amount (§0.4)."""
    if amount is None or not token:
        return t(lang, "not_published")
    return f"{format_decimal(amount)} {token.strip()}"


def _val(value: Any, lang: str) -> str:
    if value is None:
        return escape(t(lang, "not_published"))
    s = str(value).strip()
    if not s:
        return escape(t(lang, "not_published"))
    return escape(s)


def _status_label(status: str, lang: str) -> str:
    return t(lang, f"status_{status}")


def render_event_button_label(event: dict[str, Any], detail: dict[str, Any], lang: str) -> str:
    """Format inline button label per §2.3:
    '🏆 <Event short title> • <Prize pool> • Ends <date>'
    """
    short_title = (detail.get("short_title") or detail.get("title") or "Event").strip()
    if len(short_title) > 28:
        short_title = short_title[:25].rstrip() + "..."
    prize = (event.get("prize_pool_text") or "").strip() or t(lang, "not_published")
    status = event.get("status", "running")
    if status == "ended":
        prefix = f"⚪ [{t(lang, 'ended_prefix')}]"
        date_part = format_short_date(event.get("end_at"))
        return f"{prefix} {short_title} • {prize} • {date_part}"
    if status == "upcoming":
        date_part = format_short_date(event.get("start_at"))
        return f"🟡 {short_title} • {prize} • {t(lang, 'starts_label')} {date_part}"
    date_part = format_short_date(event.get("end_at"))
    return f"🏆 {short_title} • {prize} • {t(lang, 'ends_label')} {date_part}"


def _render_leaderboard_block(
    snapshot: dict[str, Any] | None,
    lang: str,
    allow_leaderboard: bool = True,
) -> list[str]:
    lines: list[str] = []
    if not allow_leaderboard:
        lines.append(
            f"<b>{t(lang, 'label_leaderboard_top10')}:</b> "
            f"{escape(t(lang, 'leaderboard_not_published_by_binance'))}"
        )
        return lines

    if not snapshot or not snapshot.get("top_10_json"):
        lines.append(
            f"<b>{t(lang, 'label_leaderboard_top10')}:</b> "
            f"{escape(t(lang, 'leaderboard_not_published_yet'))}"
        )
        return lines

    lines.append(f"<b>{t(lang, 'label_leaderboard_top10')}:</b>")
    for row in snapshot["top_10_json"][:10]:
        rank = escape(str(row.get("rank", "?")))
        user = escape(str(row.get("user_masked", "***")))
        vol = escape(str(row.get("volume", t(lang, "not_published"))))
        rew = row.get("reward")
        rew_str = f" → {escape(str(rew))}" if rew else ""
        lines.append(f"  #{rank} <code>{user}</code> • {vol}{rew_str}")

    if snapshot.get("total_participants") is not None:
        lines.append(
            f"<b>{t(lang, 'label_total_participants')}:</b> "
            f"{int(snapshot['total_participants']):,}"
        )
    else:
        lines.append(
            f"<b>{t(lang, 'label_total_participants')}:</b> "
            f"{escape(t(lang, 'not_published'))}"
        )
    if snapshot.get("total_volume") is not None:
        lines.append(
            f"<b>{t(lang, 'label_total_volume')}:</b> "
            f"{format_decimal(snapshot['total_volume'])}"
        )
    if snapshot.get("fetched_at") is not None:
        lines.append(
            f"<i>{t(lang, 'label_last_updated')}: "
            f"{escape(format_dhaka_only(snapshot['fetched_at'], lang))}</i>"
        )
    return lines


def render_spot_tournament(
    event: dict[str, Any],
    detail: dict[str, Any],
    snapshot: dict[str, Any] | None,
    lang: str,
) -> str:
    """§4A Spot Trading Tournament — Individual AND Team Tournament variant."""
    extra = detail.get("extra_json") or {}
    rank_table = detail.get("rank_table_json") or []
    is_team = extra.get("variant") == "team"

    lines: list[str] = [f"🏆 <b>{escape(detail.get('title') or '')}</b>"]
    if extra.get("season"):
        lines.append(f"<b>{t(lang, 'label_season')}:</b> {escape(str(extra['season']))}")
    lines.append(f"<b>{t(lang, 'label_status')}:</b> {_status_label(event['status'], lang)}")
    lines.append(
        f"<b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}"
    )

    pairs = extra.get("pairs")
    pairs_str = ", ".join(pairs) if isinstance(pairs, list) else pairs
    lines.append(f"<b>{t(lang, 'label_pairs')}:</b> {_val(pairs_str, lang)}")
    lines.append(f"<b>{t(lang, 'label_min_volume')}:</b> {_val(extra.get('min_volume'), lang)}")
    lines.append(f"<b>{t(lang, 'label_who_can_join')}:</b> {_val(extra.get('eligibility'), lang)}")
    lines.append(f"\n<b>{t(lang, 'label_how_to_join')}:</b>\n{_val(detail.get('how_to_join'), lang)}")

    if is_team:
        lines.append(
            f"\n<b>{t(lang, 'label_team_pool')}:</b> {_val(event.get('prize_pool_text'), lang)}"
        )
        if extra.get("team_split"):
            lines.append(
                f"<b>{t(lang, 'label_team_split')}:</b> {_val(extra.get('team_split'), lang)}"
            )
        if extra.get("volume_multipliers"):
            lines.append(
                f"<b>{t(lang, 'label_volume_multipliers')}:</b> "
                f"{_val(extra.get('volume_multipliers'), lang)}"
            )
    else:
        lines.append(
            f"\n<b>{t(lang, 'label_prize_pool')}:</b> {_val(event.get('prize_pool_text'), lang)}"
        )

    if rank_table:
        lines.append(f"\n<b>{t(lang, 'label_main_ranks')}:</b>")
        for row in rank_table:
            rng = escape(str(row.get("rank_range", "")))
            rew = escape(str(row.get("reward", "")))
            note = f" ({escape(str(row['note']))})" if row.get("note") else ""
            lines.append(f"  • <b>{rng}:</b> {rew}{note}")

    sprint_rounds = extra.get("sprint_rounds") or []
    if sprint_rounds:
        lines.append(f"\n<b>{t(lang, 'label_sprint_rounds')}:</b>")
        for sr in sprint_rounds:
            name = escape(str(sr.get("round", "Sprint")))
            period = escape(str(sr.get("period", "")))
            rew = escape(str(sr.get("reward", "")))
            lines.append(f"  • <b>{name}</b> ({period}): {rew}")

    if extra.get("proportional_formula"):
        lines.append(
            f"\n<b>{t(lang, 'label_proportional_formula')}:</b>\n"
            f"{escape(str(extra['proportional_formula']))}"
        )

    lines.append("")
    lines.extend(_render_leaderboard_block(snapshot, lang, allow_leaderboard=True))

    lines.append(
        f"\n<b>{t(lang, 'label_distribution')}:</b> {_val(extra.get('distribution'), lang)}"
    )
    lines.append(
        f"<b>{t(lang, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}"
    )
    lines.append(
        f"<i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>"
    )
    return "\n".join(lines)


def render_alpha_trading(
    event: dict[str, Any],
    detail: dict[str, Any],
    snapshot: dict[str, Any] | None,
    lang: str,
) -> str:
    """§4B Alpha Trading Competition template."""
    extra = detail.get("extra_json") or {}
    lines: list[str] = [
        f"⚡ <b>{escape(detail.get('title') or '')}</b>",
        f"<b>{t(lang, 'label_token')}:</b> {_val(extra.get('token') or event.get('prize_token'), lang)}",
        f"<b>{t(lang, 'label_round')}:</b> {_val(extra.get('round_info') or extra.get('rounds'), lang)}",
        f"<b>{t(lang, 'label_status')}:</b> {_status_label(event['status'], lang)}",
        f"<b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
    ]

    rounds_schedule = extra.get("rounds_schedule") or []
    if rounds_schedule:
        for r in rounds_schedule:
            r_name = escape(str(r.get("name", "Round")))
            r_period = escape(str(r.get("period", "")))
            lines.append(f"  • {r_name}: {r_period}")

    lines.append(
        f"<b>{t(lang, 'label_where_to_trade')}:</b> "
        f"{_val(extra.get('where_to_trade', 'Binance Wallet (Keyless) or Binance Alpha ONLY'), lang)}"
    )
    lines.append(
        f"<b>{t(lang, 'label_what_counts')}:</b> "
        f"{_val(extra.get('what_counts', 'PURCHASES ONLY after clicking [Join]. Selling, Alpha-to-Alpha pairs, and bridging excluded.'), lang)}"
    )

    early_bird = extra.get("early_bird_multipliers") or []
    if early_bird:
        lines.append(f"\n<b>{t(lang, 'label_early_bird')}:</b>")
        for row in early_bird:
            if isinstance(row, dict):
                lines.append(
                    f"  • {escape(str(row.get('day', '')))}: <b>{escape(str(row.get('multiplier', '')))}</b>"
                )
            else:
                lines.append(f"  • {escape(str(row))}")
    else:
        lines.append(
            f"<b>{t(lang, 'label_early_bird')}:</b> {escape(t(lang, 'not_published'))}"
        )

    lines.append(
        f"<b>{t(lang, 'label_rising_trader')}:</b> {_val(extra.get('rising_trader_boost'), lang)}"
    )
    lines.append(
        f"\n<b>{t(lang, 'label_pool_per_round')}:</b> "
        f"{_val(extra.get('pool_per_round') or event.get('prize_pool_text'), lang)}"
    )
    lines.append(f"<b>{t(lang, 'label_per_winner')}:</b> {_val(extra.get('per_winner'), lang)}")
    lines.append(f"<b>{t(lang, 'label_winners_count')}:</b> {_val(extra.get('winners_count'), lang)}")
    lines.append(f"<b>{t(lang, 'label_claim_info')}:</b> {_val(extra.get('claim_info'), lang)}")
    lines.append(f"\n<b>{t(lang, 'label_how_to_join')}:</b>\n{_val(detail.get('how_to_join'), lang)}")

    # Leaderboard: only shown if Binance actually published one for this event (§4B, §6.5)
    lines.append("")
    allow_lb = bool(snapshot and snapshot.get("top_10_json"))
    lines.extend(_render_leaderboard_block(snapshot, lang, allow_leaderboard=allow_lb))

    lines.append(f"\n{t(lang, 'alpha_trading_cutoff_warning')}")
    lines.append(
        f"\n<b>{t(lang, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}"
    )
    lines.append(
        f"<i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>"
    )
    return "\n".join(lines)


def render_alpha_points(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
) -> str:
    """§4C Alpha Points Events template (Airdrop / TGE / Alpha Box)."""
    extra = detail.get("extra_json") or {}
    lines: list[str] = [
        f"🎯 <b>{escape(detail.get('title') or '')}</b>",
        f"<b>{t(lang, 'label_token')}:</b> {_val(extra.get('token') or event.get('prize_token'), lang)}",
        f"<b>{t(lang, 'label_event_kind')}:</b> {_val(extra.get('event_kind'), lang)}",
        f"<b>{t(lang, 'label_status')}:</b> {_status_label(event['status'], lang)}",
        f"<b>{t(lang, 'label_threshold')}:</b> {_val(extra.get('threshold'), lang)}",
    ]
    if extra.get("current_threshold") is not None:
        lines.append(
            f"<b>{t(lang, 'label_current_threshold')}:</b> {escape(str(extra['current_threshold']))}"
        )
    lines.extend(
        [
            f"<b>{t(lang, 'label_cost_points')}:</b> {_val(extra.get('cost_points'), lang)}",
            f"<b>{t(lang, 'label_allocation')}:</b> {_val(extra.get('allocation') or event.get('prize_pool_text'), lang)}",
            f"<b>{t(lang, 'label_confirm_window')}:</b> {_val(extra.get('confirm_window', '24 hours'), lang)}",
            f"<b>{t(lang, 'label_threshold_drop')}:</b> {_val(extra.get('threshold_drop_rule'), lang)}",
            f"<b>{t(lang, 'label_claim_window')}:</b>\n"
            f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
            f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
        ]
    )
    if extra.get("remaining_pool") is not None:
        lines.append(
            f"<b>{t(lang, 'label_remaining_pool')}:</b> {_val(extra.get('remaining_pool'), lang)}"
        )
    lines.append(f"\n<b>{t(lang, 'label_how_to_claim')}:</b>\n{_val(detail.get('how_to_join'), lang)}")
    lines.append(
        f"\n💡 <b>{t(lang, 'alpha_points_explainer_title')}</b>\n"
        f"{escape(t(lang, 'alpha_points_explainer'))}"
    )
    lines.append(
        f"\n<b>{t(lang, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}"
    )
    lines.append(
        f"<i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>"
    )
    return "\n".join(lines)


def render_defi_event(
    event: dict[str, Any],
    detail: dict[str, Any],
    vault: dict[str, Any] | None,
    onchain_stats: dict[str, Any] | None,
    lang: str,
) -> str:
    """§4D DeFi Event template with on-chain participant stats & mandatory warnings."""
    extra = detail.get("extra_json") or {}
    lines: list[str] = [
        f"🌐 <b>{escape(detail.get('title') or '')}</b>",
        f"<b>{t(lang, 'label_vault_name')}:</b> {_val(extra.get('vault_name'), lang)}",
        f"<b>{t(lang, 'label_protocol')}:</b> {_val(extra.get('protocol'), lang)}",
        f"<b>{t(lang, 'label_status')}:</b> {_status_label(event['status'], lang)}",
        f"<b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
        f"<b>{t(lang, 'label_deposit_token')}:</b> {_val(extra.get('deposit_token') or (vault or {}).get('deposit_token'), lang)}",
        f"<b>{t(lang, 'label_min_deposit')}:</b> {_val(extra.get('min_deposit'), lang)}",
        f"<b>{t(lang, 'label_apy')}:</b> {_val(extra.get('apy'), lang)}",
        f"<b>{t(lang, 'label_reward_sharing')}:</b> {_val(detail.get('reward_text') or event.get('prize_pool_text'), lang)}",
        f"<b>{t(lang, 'label_hold_lock')}:</b> {_val(extra.get('lock_period'), lang)}",
        f"\n<b>{t(lang, 'label_redemption')}:</b>\n{_val(extra.get('redemption_rules'), lang)}",
    ]

    if vault and vault.get("receipt_token"):
        token_name = extra.get("receipt_token_symbol") or ""
        name_part = f"{escape(token_name)} — " if token_name else ""
        lines.append(
            f"\n<b>{t(lang, 'label_receipt_token')}:</b> "
            f"{name_part}<code>{escape(str(vault['receipt_token']))}</code> "
            f"({vault.get('receipt_decimals')} decimals)"
        )
    elif extra.get("receipt_token"):
        lines.append(
            f"\n<b>{t(lang, 'label_receipt_token')}:</b> {_val(extra.get('receipt_token'), lang)}"
        )
    else:
        lines.append(
            f"\n<b>{t(lang, 'label_receipt_token')}:</b> {escape(t(lang, 'not_published'))}"
        )

    # On-chain participant count (§7.2: ONLY if vault metadata exists)
    if vault and onchain_stats and onchain_stats.get("mint_events", 0) > 0:
        uniq = int(onchain_stats["unique_participants"])
        mints = int(onchain_stats["mint_events"])
        receipt_sym = extra.get("receipt_token_symbol") or "receipt tokens"
        total_minted = format_decimal(onchain_stats["total_minted"], max_decimals=6)
        lines.append(
            f"<b>{t(lang, 'label_participants')}:</b> <b>{uniq:,}</b> unique wallets "
            f"({mints:,} mints)\n"
            f"  <i>({escape(t(lang, 'onchain_estimate_label'))})</i>"
        )
        lines.append(
            f"<b>{t(lang, 'label_total_deposited')}:</b> {total_minted} {escape(receipt_sym)}"
        )
        if onchain_stats.get("estimated_reward_per_person") is not None:
            est = format_decimal(onchain_stats["estimated_reward_per_person"], max_decimals=2)
            lines.append(f"<b>{t(lang, 'label_est_reward_per_user')}:</b> ~${est} USD")
        lines.append(escape(t(lang, "defi_caveats")))
    else:
        lines.append(
            f"<b>{t(lang, 'label_participants')}:</b> {escape(t(lang, 'onchain_not_available'))}"
        )

    lines.append(f"\n{t(lang, 'defi_risk_warning')}")
    lines.append(f"\n<b>{t(lang, 'label_how_to_subscribe')}:</b>\n{_val(detail.get('how_to_join'), lang)}")
    lines.append(
        f"\n<b>{t(lang, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}"
    )
    lines.append(
        f"<i>{t(lang, 'label_last_updated')}: "
        f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>"
    )
    return "\n".join(lines)


def render_booster_campaign(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
) -> str:
    """§4E Booster Campaign template."""
    extra = detail.get("extra_json") or {}
    unlock_date = extra.get("unlock_date") or t(lang, "booster_unlock_unknown")
    lines: list[str] = [
        f"🚀 <b>{escape(detail.get('title') or '')}</b>",
        f"<b>{t(lang, 'label_project')}:</b> {_val(extra.get('project'), lang)}",
        f"<b>{t(lang, 'label_token')}:</b> {_val(extra.get('token') or event.get('prize_token'), lang)}",
        f"<b>{t(lang, 'label_status')}:</b> {_status_label(event['status'], lang)}",
        f"<b>{t(lang, 'label_campaign_stages')}:</b> {_val(extra.get('stages'), lang)}",
        f"<b>{t(lang, 'label_period')}:</b>\n"
        f"  • {t(lang, 'starts_label')}: {escape(format_utc_dhaka(event.get('start_at'), lang))}\n"
        f"  • {t(lang, 'ends_label')}: {escape(format_utc_dhaka(event.get('end_at'), lang))}",
        f"<b>{t(lang, 'label_alpha_threshold_join')}:</b> {_val(extra.get('alpha_threshold'), lang)}",
        f"<b>{t(lang, 'label_prize_pool')}:</b> {_val(detail.get('reward_text') or event.get('prize_pool_text'), lang)}",
    ]

    quests = extra.get("quests") or []
    if quests:
        lines.append(f"\n<b>{t(lang, 'label_quests')}:</b>")
        for idx, q in enumerate(quests, start=1):
            if isinstance(q, dict):
                action = escape(str(q.get("action", "")))
                verify = escape(str(q.get("verification", "")))
                v_part = f" <i>({verify})</i>" if verify else ""
                lines.append(f"  {idx}. {action}{v_part}")
            else:
                lines.append(f"  {idx}. {escape(str(q))}")
    else:
        lines.append(f"\n<b>{t(lang, 'label_quests')}:</b> {escape(t(lang, 'not_published'))}")

    lines.extend(
        [
            f"\n<b>{t(lang, 'label_vesting')}:</b> {_val(extra.get('vesting'), lang)}",
            f"<b>{t(lang, 'label_unlock_date')}:</b> {escape(str(unlock_date))}",
            f"<b>{t(lang, 'label_tge_date')}:</b> {_val(extra.get('tge_date'), lang)}",
            f"\n<b>{t(lang, 'label_how_to_claim')}:</b>\n{_val(detail.get('how_to_join'), lang)}",
            f"\n{t(lang, 'booster_claim_warning')}",
            f"\n<b>{t(lang, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}",
            f"<i>{t(lang, 'label_last_updated')}: "
            f"{escape(format_utc_dhaka(event.get('updated_at'), lang))}</i>",
        ]
    )
    return "\n".join(lines)


def render_event_detail(
    event: dict[str, Any],
    detail: dict[str, Any],
    lang: str,
    snapshot: dict[str, Any] | None = None,
    vault: dict[str, Any] | None = None,
    onchain_stats: dict[str, Any] | None = None,
) -> str:
    """Dispatch to the exact event-type template (§4)."""
    norm = normalize_lang(lang)
    etype = event.get("event_type")
    if etype == "spot_tournament":
        text = render_spot_tournament(event, detail, snapshot, norm)
    elif etype == "alpha_trading":
        text = render_alpha_trading(event, detail, snapshot, norm)
    elif etype == "alpha_points":
        text = render_alpha_points(event, detail, norm)
    elif etype == "defi":
        text = render_defi_event(event, detail, vault, onchain_stats, norm)
    elif etype == "booster":
        text = render_booster_campaign(event, detail, norm)
    else:
        text = render_spot_tournament(event, detail, snapshot, norm)

    if len(text) > TELEGRAM_MAX_LEN:
        # Preserve tail (official link + last updated) while truncating middle safely
        suffix = f"\n...\n<b>{t(norm, 'label_official_source')}:</b> {escape(event.get('official_url') or '')}"
        limit = TELEGRAM_MAX_LEN - len(suffix) - 20
        text = text[:limit].rsplit("\n", 1)[0] + suffix
    return text
