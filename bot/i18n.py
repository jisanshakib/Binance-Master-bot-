"""All Bengali (bn) and English (en) user-facing strings in one place."""

from __future__ import annotations

from typing import Any

LANG_PROMPT = "Choose your language / আপনার ভাষা বেছে নিন"
BTN_LANG_BN = "বাংলা"
BTN_LANG_EN = "English"

STRINGS: dict[str, dict[str, str]] = {
    "en": {
        # Navigation & Main Menu
        "main_menu_title": (
            "📊 <b>Binance Events Tracker</b>\n"
            "Select a category below to browse verified Binance events:"
        ),
        "main_menu_all_hidden": (
            "📊 <b>Binance Events Tracker</b>\n"
            "No event categories are currently available. Please check back later."
        ),
        "cat_hidden_notice": "ℹ️ This category is currently unavailable. Here is your refreshed menu:",
        "btn_main_menu": "🏠 Main Menu",
        "btn_back": "⬅️ Back",
        "btn_back_to_list": "⬅️ Back to list",
        "btn_refresh": "🔄 Refresh",
        "btn_official_link": "📢 Official Page",
        "btn_how_to_join_guide": "📘 How to Join & Earn",
        "btn_reward_calculator": "🧮 Reward Calculator",
        "btn_bme_advisor": "🤖 BME Advisor",
        "btn_alpha_volume_calc": "⚖️ Effective Volume Calculator",
        "alpha_calc_vol_prompt": (
            "⚖️ <b>Effective Volume Calculator</b> — {event_label}\n\n"
            "Enter your <b>actual purchase volume</b> in USD:\n"
            "<i>Example: 1000 or 5,000 (purchases only, numbers only)</i>"
        ),
        "alpha_calc_day_prompt": (
            "⚖️ <b>Effective Volume Calculator</b> — {event_label}\n"
            "Actual purchase volume: <b>{vol}</b>\n\n"
            "Select which <b>trading day</b> of the round you are trading on:"
        ),
        "alpha_calc_rising_prompt": (
            "⚖️ <b>Effective Volume Calculator</b> — {event_label}\n"
            "Actual purchase volume: <b>{vol}</b> · {day_label}\n\n"
            "Are you an eligible <b>Rising Trader</b>?"
        ),
        "btn_alpha_rising_yes": "✅ Yes — Rising Trader",
        "btn_alpha_rising_no": "❌ No — Regular Trader",
        "alpha_rank_app_only_note": "ℹ️ Binance does not publish Alpha Trading Top-2,000 cutoff volumes publicly. Your rank is visible only in the Binance App.",
        "btn_calc_again": "🔄 Calculate again",
        "btn_calc_other_events": "📋 Event list",
        "btn_back_to_event": "⬅️ Back to event",
        "calc_home_choose": "🧮 <b>Which event would you like to calculate?</b>",
        "calc_home_empty": "🧮 <b>Reward Calculator</b>\n\nNo Spot Tournament event is running right now.",
        "calc_stale_event": "⚠️ That event is no longer running or available. Here is the refreshed list:",
        "calc_not_ready": "⏳ Leaderboard data is not ready yet for this event. Check back after the next leaderboard update.",
        "calc_ended_no_data": "⚪ This event has ended and final leaderboard data is not available.",
        "calc_prompt": (
            "🧮 <b>Reward Calculator</b> — {event_label}\n\n"
            "Your total volume in USD?\n"
            "<i>Example: 5000 or 5,000 (numbers only)</i>"
        ),
        "calc_invalid_input": "⚠️ Please enter a valid positive number in USD (e.g. 5000 or 1,250).",
        "calc_too_large": "⚠️ That volume looks too large. Please enter a realistic trading volume in USD.",
        "calc_session_timeout": "⏱️ Calculator session timed out — back to event.",
        "btn_leaderboard": "🏆 Leaderboard",
        "btn_settings": "⚙️ Profile / Settings",
        "btn_cancel": "❌ Cancel",
        "btn_confirm": "✅ Yes",
        "btn_no": "❌ No",
        "btn_yes_delete": "✅ Yes",
        "btn_publish": "✅ Yes",
        "btn_edit_step": "✏️ Edit a step",
        "btn_open_event": "🔎 View Full Details",
        "official_link_reply": "📢 <b>Official Binance Page:</b>\n{url}",
        "text_fallback_note": "Use the menu buttons below to browse Binance events:",
        "rate_limit_paused_notice": (
            "⏳ Please slow down! You sent too many actions in a minute. "
            "Please wait <b>{duration}</b> and try again."
        ),
        "rate_limit_owner_alert": (
            "🛡️ <b>Rate Limit 24h Penalty Triggered</b>\n\n"
            "• User ID: <code>{user_id}</code>\n"
            "• Username: {username}\n"
            "• Violation count: <b>{violations}</b>\n"
            "• Action: paused for 24 hours (notifications unaffected)."
        ),
        # Categories & Subcategories
        "cat_binance_internal": "🏦 Binance Internal",
        "cat_binance_web3": "🌐 Binance Web3",
        "cat_binance_alpha": "⚡ Binance Alpha",
        "choose_subcategory": "<b>{category}</b>\nChoose a sub-category:",
        "event_list_header": (
            "<b>{subcategory}</b>\n"
            "Tap an event for full verified details.\n"
            "<i>Running events are listed first (soonest ending first).</i>"
        ),
        "no_events": (
            "<b>{subcategory}</b>\n\n"
            "No active or recent events right now. Tap 🔄 Refresh to check again."
        ),
        "refreshed_toast": "Refreshed!",
        "event_not_found": "This event is no longer available.",
        # Status labels
        "status_running": "🟢 Running",
        "status_upcoming": "🟡 Upcoming",
        "status_ended": "⚪ Ended",
        "status_hidden": "👁️ Hidden",
        "status_deleted": "🗑️ Deleted",
        "status_needs_review": "⚠️ Needs Review",
        "ended_prefix": "Ended",
        "ends_label": "Ends",
        "starts_label": "Starts",
        # Shared labels & disclaimers
        "not_published": "Not published",
        "translation_pending": "Translation pending",
        "label_season": "Season",
        "label_status": "Status",
        "label_period": "Period",
        "label_pairs": "Eligible Pairs",
        "label_min_volume": "Minimum Volume",
        "label_who_can_join": "Who Can Join",
        "label_how_to_join": "How to Join",
        "label_prize_pool": "Prize Pool",
        "label_main_ranks": "Main Rank Table",
        "label_sprint_rounds": "Sprint Rounds",
        "label_proportional_formula": "Proportional Pool Formula",
        "label_leaderboard_top10": "Live Leaderboard (Top 10)",
        "label_total_participants": "Total Eligible Participants",
        "label_total_volume": "Total Volume",
        "label_distribution": "Reward Distribution & Expiry",
        "label_official_source": "Official Binance Source",
        "label_last_updated": "Last Updated",
        "leaderboard_not_published_yet": "Leaderboard not published yet",
        "leaderboard_not_published_by_binance": "Leaderboard not published by Binance",
        # Spot Trading Tournament Short Card labels
        "spot_after_1000_not_published": "After Top 1,000: not published by Binance yet",
        "label_after_1000": "After Top 1,000",
        "spot_after_1000_users": "{count} users",
        "spot_ranked_suffix": " ({ranked} ranked participants)",
        "spot_under_1000_notice": "1,000 or fewer ranked participants so far ({ranked} ranked participants)",
        "spot_admin_entered_suffix": " (admin-entered)",
        "label_after_1000_volume": "Their total volume",
        "label_per_1000_volume": "Per 1,000 volume",
        "spot_cap_suffix": " (cap {cap} {token} per user)",
        "label_leaderboard_updated": "Leaderboard updated",
        "label_tier_cutoffs": "Tier Cutoffs (Min Volume)",
        "label_official_link": "Official Binance Link",
        # Team Tournament labels (§4A)
        "label_team_pool": "Dynamic Prize Pool",
        "label_team_split": "Team Reward Split",
        "label_volume_multipliers": "Volume Weighting",
        # Alpha Trading labels (§4B)
        "label_token": "Token",
        "label_round": "Round",
        "label_where_to_trade": "Where to Trade",
        "label_what_counts": "What Counts",
        "label_early_bird": "Early Bird Boost Multipliers",
        "label_rising_trader": "Rising Trader Boost",
        "label_pool_per_round": "Prize Pool per Round",
        "label_per_winner": "Reward per Winner",
        "label_winners_count": "Winners Count",
        "label_claim_info": "Claim Method & Deadline",
        "alpha_trading_cutoff_warning": (
            "⚠️ <b>Important:</b> Binance does NOT publish the Top 2,000 cutoff "
            "volume. This bot cannot tell you the exact volume needed and will "
            "never present an estimated cutoff as a fact."
        ),
        # Alpha Points labels (§4C)
        "label_event_kind": "Type",
        "label_threshold": "Phase 1 Threshold",
        "label_current_threshold": "Current Live Threshold",
        "label_cost_points": "Cost to Claim",
        "label_allocation": "Allocation per Claim",
        "label_confirm_window": "Confirm Window",
        "label_threshold_drop": "Threshold Drop Rule",
        "label_claim_window": "Claim Window",
        "label_remaining_pool": "Remaining Pool",
        "label_how_to_claim": "How to Claim",
        "alpha_points_explainer_title": "What are Alpha Points?",
        "alpha_points_explainer": (
            "Daily snapshot at 23:59:59 UTC (rolling 15-day window). "
            "Balance points: $100–999 = 1/day, $1k–9.9k = 2/day, $10k–99.9k = 3/day, "
            "$100k+ = 4/day. Volume points (Alpha purchases only; requires ≥$100 balance): "
            "$2 = 1 pt, doubling adds +1 pt ($1,024 = 10 pts). Points are spent only when "
            "you confirm a claim (typically 15 pts)."
        ),
        "alpha_points_join_guide_rules": (
            "📌 <b>How Binance Alpha Points Work (Verified Rules):</b>\n"
            "• <b>Balance points (1–4/day):</b> $100–$999 = 1/day · $1k–$9,999 = 2/day · $10k–$99,999 = 3/day · $100k+ = 4/day.\n"
            "• <b>Volume points (doubling):</b> Alpha token buys only — $2 = 1 pt, $4 = 2 pts, $8 = 3 pts… each doubling adds +1 pt ($1,024 = 10 pts).\n"
            "• <b>$100 minimum balance:</b> You must hold at least $100 eligible balance to earn volume points.\n"
            "• <b>15-day rolling expiry:</b> Points count over the last 15 days and expire on a rolling basis.\n"
            "• <b>Daily snapshot:</b> Taken at 23:59:59 UTC (05:59:59 Dhaka).\n"
            "• <b>Claim cost spent on confirm:</b> Points are deducted only when you confirm your claim.\n"
            "• <b>Two-phase claim:</b> Phase 1 requires a higher threshold; Phase 2 lowers the threshold while slots last."
        ),
        # DeFi Event labels (§4D)
        "label_vault_name": "Vault",
        "label_protocol": "Protocol",
        "label_deposit_token": "Deposit Token",
        "label_min_deposit": "Minimum Deposit",
        "label_apy": "APY (estimated, changes)",
        "label_reward_sharing": "Reward Pool & Sharing",
        "label_hold_lock": "Hold / Lock Period",
        "label_redemption": "⚠️ Redemption Rules & Wait Time",
        "label_receipt_token": "Receipt Token",
        "label_participants": "Participants",
        "label_total_deposited": "Total Deposited (On-Chain)",
        "label_est_reward_per_user": "Estimated Reward / Participant",
        "label_how_to_subscribe": "How to Subscribe",
        "onchain_estimate_label": "On-chain estimate, not Binance's official number",
        "onchain_not_available": "Participant count not available yet",
        "defi_caveats": (
            "ℹ️ On-chain estimate, not Binance's official number. Direct depositors "
            "are also counted; one user with multiple wallets is counted multiple times; "
            "exits cannot be subtracted from burn logs."
        ),
        "defi_risk_warning": (
            "⚠️ <b>Risk Warning:</b> Principal is NOT protected. Losses are possible "
            "(market, credit, liquidity, and smart-contract risk). Read redemption lock "
            "terms carefully before subscribing."
        ),
        # Booster Campaign labels (§4E)
        "label_project": "Project",
        "label_campaign_stages": "Campaign Weeks / Stages",
        "label_alpha_threshold_join": "Alpha Points Threshold",
        "label_quests": "Quests & Verification",
        "label_vesting": "Vesting / Lock-up Schedule",
        "label_unlock_date": "Unlock Date",
        "label_tge_date": "TGE Date",
        "booster_unlock_unknown": "Not announced yet — decided by the project",
        "booster_claim_warning": (
            "⚠️ Rewards stay LOCKED until the project unlocks them. After each weekly "
            "lock-up ends, you must CLAIM MANUALLY in Binance Wallet (Discover > Booster "
            "or Rewards). Claiming is on-chain and may require a small amount of BNB for gas. "
            "This bot does NOT track your personal quest completion."
        ),
        # Settings & About
        "settings_title": (
            "⚙️ <b>Profile / Settings</b>\n\n"
            "Language: <b>English</b>\n"
            "Notifications: <b>{notif_state}</b>"
        ),
        "notif_on": "ON 🔔",
        "notif_off": "OFF 🔕",
        "btn_change_lang": "🌐 Language: বাংলা / English",
        "btn_toggle_notif": "🔔 Notifications: {notif_state}",
        "btn_notif_subscription": "🔔 Notification Subscription",
        "notif_subs_title": (
            "🔔 <b>Notification Subscription</b>\n\n"
            "Choose which categories send you notifications (tap to toggle 🟢 ON / 🔴 OFF).\n"
            "<i>Turning a category OFF stops all notifications for it; browsing events in the bot is unaffected.</i>"
        ),
        "notif_sub_on_confirm": (
            "🟢 <b>{category}</b> notifications are now <b>ON</b>.\n"
            "• You will receive future alerts for this category (no backlog for past events)."
        ),
        "notif_sub_off_confirm": (
            "🔴 <b>{category}</b> notifications are now <b>OFF</b>.\n"
            "• Zero notifications will be sent for this category.\n"
            "• Browsing events in the bot remains unaffected."
        ),
        "alpha_claim_sub_label": "Alpha Claim Alert",
        "alpha_claim_sub_on_confirm": (
            "🟢 <b>Alpha Claim Alert</b> is now <b>ON</b>.\n"
            "• You will receive Alpha Points claim alerts (details found, live, phase drop, ending) independently from Binance Alpha Trading alerts."
        ),
        "alpha_claim_sub_off_confirm": (
            "🔴 <b>Alpha Claim Alert</b> is now <b>OFF</b>.\n"
            "• Zero Alpha Points claim alerts will be sent to you.\n"
            "• Alpha Trading alerts still follow your Binance Alpha category toggle."
        ),
        "btn_about": "ℹ️ About / Disclaimer",
        "about_text": (
            "ℹ️ <b>About / Disclaimer</b>\n\n"
            "• This bot reads official Binance pages and public on-chain blockchain data.\n"
            "• This is <b>NOT</b> an official Binance bot.\n"
            "• Participant counts for DeFi events are <b>on-chain estimates, not Binance's "
            "official numbers</b>.\n"
            "• This bot is read-only. It will NEVER ask for your seed phrase, private key, "
            "wallet login, or Binance password.\n"
            "• Always verify details on the official Binance link before joining any event."
        ),
        # Notifications (§2.6, Reply Keyboard §4)
        "notif_new_event": (
            "🆕 <b>New Binance Event Detected!</b>\n\n"
            "<b>{title}</b>\n"
            "📂 Category: {category}\n"
            "🎁 Prize Pool: {prize_pool}\n"
            "{end_time}\n"
            "📢 {official_url}\n\n"
            "Open this category from your menu to view full details."
        ),
        "notif_leaderboard": (
            "🏆 <b>Leaderboard Updated!</b>\n\n"
            "<b>{title}</b> leaderboard updated — {summary}\n"
            "📢 Official link: {official_url}\n"
            "Open this event from your menu to see the full leaderboard."
        ),
        "notif_ending_soon": (
            "⏳ <b>Event Ending in ~24 Hours!</b>\n\n"
            "<b>{title}</b>\n"
            "🎁 Prize Pool: {prize_pool}\n"
            "{end_time}\n"
            "📢 {official_url}\n\n"
            "Open this event from your menu for full details."
        ),
        "notif_ended": (
            "🏁 <b>Event Ended</b>\n\n"
            "<b>{title}</b> has ended.\n"
            "{final_summary}\n"
            "📢 {official_url}\n"
            "Open this event from your menu to view details."
        ),
        # Admin Panel (§11)
        "admin_only_owner": "Only the owner can do that.",
        "owner_menu_title": "👑 <b>Owner Panel</b>\nRole: <b>OWNER</b>\nSelect an action:",
        "admin_menu_title": "🛠️ <b>Admin Panel</b>\nRole: <b>{role}</b>\nSelect an action:",
        "btn_admin_panel": "🛠️ Admin Panel",
        "btn_panel_lang": "🌐 Language: বাংলা / English",
        "admin_text_fallback_note": "Use the panel buttons below:",
        "btn_admin_all_events": "📋 All Events",
        "btn_admin_needs_review": "⏳ Pending Review ({count})",
        "rev_cats_title": "⏳ <b>Pending Review ({total})</b>\nSelect a category to review flagged events:",
        "rev_cat_list_title": "⏳ <b>{category} — Pending Review ({count})</b>\nSelect an event to inspect, complete, or manage:",
        "rev_cat_empty": "⏳ <b>{category} — Pending Review (0)</b>\nNo pending events in this category.",
        "rev_card_template": (
            "⚠️ <b>{title}</b>\n"
            "Category: <b>{category}</b> · Type: <b>{event_type}</b>\n"
            "<b>Reason:</b> {reason}\n"
            "{official_link}"
        ),
        "rev_link_missing": "🔗 Official Link: <i>Missing or invalid official Binance link</i>",
        "btn_rev_complete_publish": "✏️ Complete info & Publish",
        "btn_rev_publish_now": "✅ Publish Now",
        "btn_rev_hide": "👁️ Hide",
        "btn_rev_delete": "🗑️ Delete",
        "btn_rev_back": "⬅️ Back",
        "rev_complete_header": (
            "✏️ <b>Complete info &amp; Publish</b>\n"
            "<b>{title}</b>\n\n"
            "{fields_summary}\n\n"
            "{checklist_block}"
        ),
        "rev_checklist_blocked": "❌ <b>Cannot publish yet — fix remaining issue(s):</b>\n{errors}",
        "rev_checklist_ready": "✅ <b>Pre-publish checklist passed!</b> Tap <b>Publish Now</b> to publish.",
        "rev_published_ok": "✅ Event published and removed from Pending Review!",
        "rev_hidden_ok": "👁️ Event hidden and removed from Pending Review.",
        "rev_deleted_ok": "🗑️ Event deleted and removed from Pending Review.",
        "admin_notif_pending_review": (
            "⚠️ <b>Pending Review — {sector}</b>\n"
            "📌 {title}\n"
            "❌ Issue: {reason}\n"
            "🕐 Received: {received_time}"
        ),
        "btn_admin_open_review_card": "🔍 Review: {short_title}",
        "btn_admin_manual_add": "➕ Add Event Manually",
        "btn_admin_manage_admins": "👥 Manage Admins",
        "btn_admin_stats": "📊 Stats",
        "btn_owner_scan_all": "🔍 Check All Events & Add",
        "btn_admin_error_logs": "🧾 Error Logs",
        "btn_admin_cat_visibility": "👁️ Category Visibility",
        "btn_admin_feature_control": "🎛️ Feature Free/Premium",
        "admin_feat_header": (
            "🎛️ <b>Feature Free / Premium Control</b>\n\n"
            "Affected non-premium users: <b>{affected}</b>\n"
            "Tap any feature below to toggle between 🔓 Free and 🔒 Premium (with confirmation):"
        ),
        "admin_feat_confirm": (
            "⚠️ <b>Confirm Feature Access Change</b>\n\n"
            "• Feature: <b>{feature}</b>\n"
            "• Change: <b>{from_state}</b> → <b>{to_state}</b>\n"
            "• Affected non-premium users: <b>{affected}</b>\n"
            "• Broadcast: <b>{preview}</b>\n\n"
            "Confirm to update access immediately and notify affected users?"
        ),
        "btn_admin_feat_confirm": "✅ Confirm & Notify",
        "admin_feat_done": (
            "✅ <b>Updated: {feature} → {to_state}</b>\n"
            "📣 Broadcast report — Sent: <b>{sent}</b> | Skipped: <b>{skipped}</b> | Failed: <b>{failed}</b>"
        ),
        "admin_feat_noop": "ℹ️ No change needed — feature already in that state.",
        "cat_vis_state_showing": "🟢 Showing",
        "cat_vis_state_hidden": "🔴 Hidden",
        "admin_cat_vis_header": (
            "👁️ <b>Category Visibility (Public Users)</b>\n\n"
            "Tap any category below to flip between <b>🟢 Showing</b> and <b>🔴 Hidden</b>.\n"
            "<i>Changes take effect immediately for public users. Admin/Owner views and background updates continue normally.</i>"
        ),
        "admin_cat_vis_hidden_confirm": (
            "🔴 <b>{category}</b> is now <b>Hidden</b> from public users.\n"
            "• Removed from public Home menu, event lists, details, join guides, and Reward Calculator.\n"
            "• Public user notifications for this category are suppressed (not queued).\n"
            "• Background updates and Admin/Owner views continue normally."
        ),
        "admin_cat_vis_shown_confirm": (
            "🟢 <b>{category}</b> is now <b>Showing</b> to public users.\n"
            "• Category and current events are visible again immediately.\n"
            "• No backlog notifications will be sent for events/updates during the hidden period; only future changes will notify."
        ),
        "btn_event_id_setup": "🆔 Event ID Setup",
        "btn_event_id_setup_missing": "🆔 Event ID Setup ({count} missing)",
        "owner_alert_missing_event_id": (
            "🆔 <b>New Spot Tournament Needs Event ID</b>\n\n"
            "<b>{title}</b>\n"
            "🎁 Prize Pool: {prize_pool}\n"
            "⏰ Ends: {end_time}\n"
            "🔗 Landing Page: {landing_url}\n\n"
            "Tap the button below to add its Main Leaderboard Resource ID."
        ),
        "btn_owner_alert_set_event_id": "🆔 Set Event ID: {short_title}",
        "evid_list_missing_header": (
            "🆔 <b>Event ID Setup</b> — <b>{count}</b> Spot Tournament event(s) missing an Event ID\n"
            "<i>Running events first, then upcoming (newest first). Tap an event to set its Main Leaderboard Resource ID:</i>"
        ),
        "evid_list_all_set_header": (
            "✅ <b>All Spot Tournaments Have Event IDs!</b>\n"
            "No running or upcoming Spot Tournament is missing a Leaderboard Resource ID.\n\n"
            "{events_summary}\n\n"
            "<i>Tap an event below if you want to inspect or replace its Event ID.</i>"
        ),
        "evid_list_no_spot_events": (
            "ℹ️ <b>Event ID Setup</b>\n\n"
            "There are no running or upcoming Spot Trading Tournament events right now."
        ),
        "evid_status_not_set": "Not set yet",
        "evid_status_verified": "<code>{rid}</code> (Verified ✅)",
        "evid_status_unverified": "<code>{rid}</code> (Unverified ⚠️)",
        "evid_entry_prompt": (
            "🆔 <b>Set Event ID (Main Leaderboard Resource ID)</b>\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Landing Page:</b> {landing_url}\n"
            "<b>Current Event ID:</b> {current_status}\n\n"
            "<b>Quick steps:</b> Open the landing page on a PC in Chrome → F12 → Network → filter <code>summary/list</code> → click <b>Main Reward Pool</b> → open <code>list</code> Payload → copy <code>resourceId</code>.\n"
            "<i>Need step-by-step help? Tap 📖 How to collect Event ID below.</i>\n\n"
            "Paste the <b>digits-only</b> Main <code>resourceId</code> now (example: <code>100048970</code>).\n"
            "<i>Do NOT paste a Sprint Round ID.</i>"
        ),
        "evid_full_guide": (
            "📖 <b>How to Collect Event ID (Main Leaderboard Resource ID)</b>\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Landing Page:</b> {landing_url}\n\n"
            "1. Open the event landing page on a PC in Chrome (link above).\n"
            "2. Press <b>F12</b>, open the <b>Network</b> tab.\n"
            "3. Filter: <code>summary/list</code>\n"
            "4. Reload the page, click <b>\"Main Reward Pool\"</b>.\n"
            "5. Click the <b>\"list\"</b> request, open <b>Payload</b>.\n"
            "6. Copy the <code>resourceId</code> number (digits only, e.g. <code>100048970</code>) and paste it here.\n\n"
            "<b>Note:</b> Use the <b>Main Reward Pool</b> ID, NOT a Sprint Round ID. Mobile cannot do this easily; a PC is needed. One ID per season — set once."
        ),
        "btn_evid_guide": "📖 How to collect Event ID",
        "btn_evid_enter_now": "🆔 Enter Event ID Now",
        "btn_evid_try_another": "🔄 Try Another ID",
        "btn_evid_retry_probe": "🔄 Retry Verification",
        "btn_evid_confirm_save": "✅ Confirm & Save",
        "btn_evid_save_unverified": "⚠️ Save as Unverified",
        "btn_evid_next_missing": "➡️ Next: {short_title}",
        "evid_bad_format_empty": "❌ Event ID cannot be empty. Paste digits only (example: <code>100048970</code>). Nothing was saved.",
        "evid_bad_format_not_digits": "❌ Invalid format: Event ID must contain <b>digits only</b> (no letters, spaces, or URLs — example: <code>100048970</code>). Nothing was saved.",
        "evid_bad_format_out_of_range": "❌ Invalid length/range: Event ID must be 6–15 digits (example: <code>100048970</code>). Nothing was saved.",
        "evid_probing": "🔍 <b>Checking Event ID</b> <code>{rid}</code> politely with Binance (1 page probe)…",
        "evid_wrong_id": (
            "❌ <b>This Event ID looks wrong:</b> {reason}.\n"
            "Please check and try another ID.\n\n"
            "<i>Nothing was saved.</i>"
        ),
        "evid_reason_http_illegal_param": "Binance rejected this ID (HTTP error / illegal parameter: {detail})",
        "evid_reason_api_rejected": "Binance API rejected this ID ({detail})",
        "evid_reason_empty_data": "Binance returned empty data for this ID ({detail})",
        "evid_reason_row_resource_id_mismatch": "Returned rows belong to a different resourceId ({detail})",
        "evid_warn_zero_eligible_running": "0 eligible/ranked users returned for an already-running event ({detail}) — likely wrong or empty ID",
        "evid_warn_upcoming_empty": "0 ranked users so far (event is upcoming and has not populated yet)",
        "evid_warn_updated_time_missing": "Leaderboard updatedTime is missing or 0 — may be wrong/inactive ID",
        "evid_warn_updated_time_before_start": "Leaderboard updatedTime is BEFORE this event's start ({detail}) — likely a different event's ID",
        "evid_warn_updated_time_after_end": "Leaderboard updatedTime is far outside this event's period ({detail}) — likely a different event's ID",
        "evid_warn_duplicate_other_event": "This ID is already assigned to another event ({detail})",
        "evid_warn_sprint_pattern_proximity": "Warning (heuristic): this ID is very close to a known Main ID ({detail}) — it may be a Sprint Round ID, not Main Reward Pool",
        "evid_warn_sprint_scale_heuristic": "Warning (heuristic): row/reward pattern looks like a Sprint Round (Top-5 only), not Main Reward Pool",
        "evid_warn_low_ranked_for_age": "Warning (heuristic): unusually low ranked count for event age ({detail}) — may be Sprint or another event",
        "evid_warn_top_vol_below_min": "Cross-check warning: Top 1 volume is below this event's stated minimum volume ({detail})",
        "evid_warn_volumes_not_descending": "Cross-check warning: ranked volumes are not in descending order ({detail})",
        "evid_warning_screen": (
            "❌ <b>This Event ID looks wrong / has strong warnings:</b>\n"
            "{warnings_block}\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Submitted ID:</b> <code>{rid}</code>\n"
            "{probe_summary}\n\n"
            "<i>Nothing was saved. Please check and try another ID (or only tap \"Save as Unverified\" if you are certain and want to override).</i>"
        ),
        "evid_blocked_screen": (
            "⚠️ <b>Verification Could Not Complete</b> (NOT marked as wrong ID)\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Submitted ID:</b> <code>{rid}</code>\n"
            "<b>Reason:</b> Binance probe was rate-limited, blocked, or unreachable (<code>{detail}</code>). Details logged in Error Logs.\n\n"
            "You can retry verification shortly or save this ID as <b>Unverified</b> for now."
        ),
        "evid_confirm_screen": (
            "✅ <b>Live Probe Passed — Please Confirm Match</b>\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Submitted ID:</b> <code>{rid}</code>\n"
            "{probe_summary}\n\n"
            "ℹ️ <i>Note: A valid Binance ID from a DIFFERENT tournament can still pass technical checks. "
            "Please confirm the ranked count, top volume, and updated time above match THIS event before saving.</i>"
        ),
        "evid_probe_summary_block": (
            "• Ranked count: <b>{ranked}</b>\n"
            "• Top 1 volume: <b>{top_vol}</b>\n"
            "• Leaderboard updated: <b>{updated}</b>"
        ),
        "evid_saved_verified_summary": (
            "✅ <b>Event ID Saved & Locked 🔒</b>\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Event ID:</b> <code>{rid}</code> (Verified)\n"
            "{lb_summary}\n"
            "{next_note}"
        ),
        "evid_saved_unverified_summary": (
            "⚠️ <b>Event ID Saved as Unverified 🔒</b>\n\n"
            "<b>Event:</b> {title}\n"
            "<b>Event ID:</b> <code>{rid}</code> (<b>Unverified</b>)\n"
            "<i>Saved by explicit override. You can run 🔄 Update Leaderboard or re-verify anytime.</i>\n"
            "{next_note}"
        ),
        "evid_all_remaining_done": "\n🎉 All running/upcoming Spot Tournaments now have an Event ID!",
        "evid_remaining_prompt": "\n📌 <b>{remaining}</b> Spot Tournament event(s) still missing an Event ID. Tap <b>Next</b> below to continue.",
        "evid_stale_notice": "⚠️ That Event ID screen expired or belonged to another event. Nothing was saved.",
        "generic_user_error": "Something went wrong while processing your request. Please try again in a moment.",
        "cold_loading": "⏳ Preparing live token data, please wait a moment...",
        "err_logs_header": (
            "🧾 <b>Error Logs</b> (Filter: <b>{filter}</b>)\n\n"
            "<b>Last 24h:</b> 🚨 Critical: <b>{crit}</b> | ❌ Error: <b>{err}</b> | "
            "⚠️ Warning: <b>{warn}</b> | ℹ️ Info: <b>{info}</b>\n"
            "<b>Last Critical:</b> {last_crit}\n"
            "{checkers_block}\n"
            "Total matching entries: <b>{total}</b>"
        ),
        "err_logs_empty": "No error log entries match this filter.",
        "err_logs_not_found": "Error log entry not found.",
        "btn_err_download_txt": "📄 Download Error Logs (.txt)",
        "btn_err_download_last50": "📄 Download Last 50 (.txt)",
        "btn_err_explain_bn": "🤖 Explain Latest Error (BN)",
        "btn_err_copy_muse": "📋 Copy for Muse",
        "btn_err_copy_last10": "📋 Copy last 10 errors",
        "btn_err_clear": "🗑 Clear logs",
        "btn_err_yes_clear": "✅ Yes",
        "err_download_caption": "📄 Error Logs report ({count} errors, newest first, secrets redacted). Send this file to Muse for review.",
        "err_download_rate_limited": "⏳ Please wait {seconds}s before downloading Error Logs again.",
        "err_download_empty": "No error logs to export yet.",
        "err_clear_confirm": "Clear ALL error logs from the database? This cannot be undone.",
        "err_cleared_ok": "🗑 Cleared <b>{count}</b> error log entries.",
        "gemini_err_not_configured": "⚠️ Gemini AI is not configured (set GEMINI_API_KEY in Render Environment). Bot continues without AI.",
        "gemini_err_auth_invalid": "⚠️ Gemini API key invalid or permission denied (HTTP {status}). Check GEMINI_API_KEY in Render Environment. Details logged in Error Logs.",
        "gemini_err_model_not_found": "⚠️ Gemini model '{model}' not found or not available for your API key/tier (HTTP {status}). Check GEMINI_MODEL in Render Environment. Details logged in Error Logs.",
        "gemini_err_quota": "⚠️ Gemini quota exhausted or rate-limited (HTTP {status}). Wait and try again later. Details logged in Error Logs.",
        "gemini_err_timeout_network": "⚠️ Gemini request timed out or network failed. Try again shortly. Details logged in Error Logs.",
        "gemini_err_schema": "⚠️ Gemini response failed JSON/schema validation. Details logged in Error Logs.",
        "gemini_err_numbers_unverified": "⚠️ Gemini draft discarded because numbers did not match the official source text. Details logged in Error Logs.",
        "gemini_err_http": "⚠️ Gemini request failed (HTTP {status}, model '{model}'). Details logged in Error Logs.",
        "gemini_err_unknown": "⚠️ Gemini request failed (see Error Logs for details). Bot continues without AI.",
        "rate_limited_toast": "Please wait a moment before tapping again.",
        "invalid_callback_toast": "This button is outdated or invalid.",
        "btn_prev_page": "◀️ Previous",
        "btn_next_page": "Next ▶️",
        "scan_progress_start": "🔍 <b>Full Scan Started</b>\nChecking Spot, Web3 (DeFi + Booster + Pre-TGE), and Alpha sources…",
        "scan_progress_sources_header": "🔍 <b>Full Scan in Progress</b>",
        "scan_progress_found_so_far": "Found so far: <b>{found}</b>",
        "scan_progress_validating": "🔍 <b>Full Scan in Progress</b>\nValidating discovered events & deduplicating…",
        "scan_progress_live": "🔍 <b>Full Scan in Progress</b>\nUpdating Spot leaderboards & on-chain DeFi counts…",
        "scan_already_running": "⏳ A full scan is already running. Please wait for it to finish.",
        "scan_cooldown": "⏳ Please wait {seconds}s before running another full scan.",
        "scan_summary_header": (
            "✅ <b>Owner Full Scan Complete</b> ({duration})\n\n"
            "• Found: <b>{found}</b>\n"
            "• Already in bot / skipped: <b>{skipped}</b>\n"
            "• Newly added: <b>{added}</b>\n"
            "• Failed / invalid: <b>{invalid}</b>"
        ),
        "scan_summary_partial_header": (
            "⚠️ <b>Owner Full Scan Complete (Partial)</b> ({duration})\n\n"
            "• Found: <b>{found}</b>\n"
            "• Already in bot / skipped: <b>{skipped}</b>\n"
            "• Newly added: <b>{added}</b>\n"
            "• Failed / invalid: <b>{invalid}</b>"
        ),
        "scan_summary_all_failed_header": (
            "❌ <b>Owner Full Scan Failed — All Sources Failed</b> ({duration})\n\n"
            "⚠️ Could not verify live events because all checked sources failed. "
            "Existing events are untouched — please try again later."
        ),
        "scan_total_cap_note": "⏱️ Scan reached the maximum total time cap; partial results collected so far were kept.",
        "scan_section_per_source": "Per-Source Breakdown",
        "scan_section_per_type": "Per-Type Breakdown",
        "scan_section_added": "Newly Added Events",
        "scan_section_defi": "DeFi Events Scan",
        "scan_section_invalid": "Flagged / Invalid Events",
        "scan_section_source_errors": "Failed Sources",
        "scan_source_error_note": "Existing events were kept untouched. Failed sources are reported above instead of claiming zero events.",
        "btn_cancel_scan": "❌ Cancel Scan",
        "scan_progress_cancel_hint": "\n<i>Running in background — tap Cancel Scan or navigate freely.</i>",
        "scan_cancelling": "🛑 <b>Cancelling Full Scan…</b>\nStopping cleanly at the next safe checkpoint; partial results will be sent shortly.",
        "scan_nothing_to_cancel": "ℹ️ No full scan is currently running.",
        "scan_summary_cancelled_header": (
            "🛑 <b>Owner Full Scan Cancelled</b> ({duration})\n\n"
            "• Found (inspected): <b>{found}</b>\n"
            "• Already in bot / skipped: <b>{skipped}</b>\n"
            "• Newly added: <b>{added}</b>\n"
            "• Failed / invalid: <b>{invalid}</b>"
        ),
        "admin_events_filter": "📋 <b>Manage Events</b>\nFilter by status:",
        "btn_filter_running": "🟢 Running",
        "btn_filter_upcoming": "🟡 Upcoming",
        "btn_filter_hidden": "👁️ Hidden",
        "btn_filter_ended": "⚪ Ended",
        "btn_filter_deleted": "🗑️ Deleted",
        "btn_open_premium_webapp": "⚡ Open BME Premium Portal",
        "btn_view_premium_benefits": "View Premium Benefits",
        "btn_profile": "Profile",
        "btn_renew_premium": "🔄 Renew Premium",
        "nonpremium_home_title": (
            "👑 <b>Binance Master Event (BME) — Premium</b>\n\n"
            "An active BME Premium subscription is required to access live Binance events, "
            "reward calculators, leaderboards &amp; instant alerts.\n\n"
            "Use the buttons below to view Premium benefits or check your Profile:"
        ),
        "profile_renew_prompt": "⏳ Your subscription is expiring soon. Tap below to renew early — remaining days are added on top:",
        "profile_subscribe_prompt": "⚡ Tap below to activate BME Premium with USDT (BSC) or apply as a 3,000+ Channel Admin:",
        "premium_pitch_message": (
            "👑 <b>Binance Master Event (BME) — Premium Access</b>\n\n"
            "Unlock the full edge across every verified Binance opportunity:\n"
            "• 🏦 <b>Binance Internal</b> — Spot Trading Tournaments, live After-Top-1,000 counts &amp; exact per-1,000 USDT reward estimates\n"
            "• 🌐 <b>Binance Web3</b> — DeFi Equal-Share priority alerts, live Booster participant/slot alerts &amp; Pre-TGE commit/allocation alerts\n"
            "• ⚡ <b>Binance Alpha</b> — Alpha Points claims, threshold drops &amp; Alpha Trading full multiplier schedules\n"
            "• 🧮 <b>Smart Calculators</b> — Spot Reward &amp; Alpha Effective Volume calculators\n"
            "• 🔔 <b>Instant Push Alerts</b> — Real-time Dhaka countdowns, never miss a profitable window\n\n"
            "Tap below to choose your plan (1M–1Y), verify USDT (BSC) instantly, or apply for Free Unlimited if you run a 3,000+ Telegram channel:"
        ),
        "premium_gate_denied": (
            "🔒 <b>Premium Feature Locked</b>\n\n"
            "An active <b>Binance Master Event (BME)</b> subscription is required to access this feature.\n"
            "Tap below to activate instantly with USDT (BSC) or apply as a 3,000+ Channel Admin:"
        ),
        "btn_filter_review": "⚠️ Needs Review",
        "admin_event_actions": (
            "🛠️ <b>Admin Event Controls</b>\n\n"
            "<b>{title}</b>\n"
            "Type: <code>{event_type}</code> | Status: <b>{status}</b>\n"
            "Hidden: <b>{is_hidden}</b> | Needs Review: <b>{needs_review}</b>\n"
            "Locked fields: {locked}"
        ),
        "btn_admin_edit": "✏️ Edit Details",
        "btn_admin_hide": "👁️ Hide",
        "btn_admin_unhide": "👁️ Unhide",
        "btn_admin_delete": "🗑️ Delete",
        "btn_admin_restore": "♻️ Restore",
        "btn_admin_refresh_now": "🔄 Refresh Now",
        "btn_admin_update_leaderboard": "🔄 Update Leaderboard",
        "lb_update_progress": "🔄 <b>Updating leaderboard from Binance…</b>\nFetching paginated ranked rows politely.",
        "lb_update_summary_updated": "✅ <b>Leaderboard Updated</b> (users notified)",
        "lb_update_summary_unchanged": "ℹ️ <b>Leaderboard Unchanged</b> (no DB rewrite / no notification)",
        "lb_update_cooldown": "⏳ Please wait {seconds}s before updating this leaderboard again.",
        "lb_update_blocked_202": (
            "⚠️ Binance landing page returned HTTP 202 challenge (not bypassed). "
            "Set <b>Leaderboard Resource ID</b> in Edit Details or use <b>Set After-1,000 Stats</b>."
        ),
        "lb_update_failed": "⚠️ Leaderboard update failed — kept last good snapshot (logged in Error Logs).",
        "btn_admin_ai_bn_draft": "🤖 AI Bengali Draft",
        "btn_admin_retranslate_bn": "🌐 Re-translate BN",
        "btn_admin_join_guide": "📘 Join Guide (BN/EN)",
        "btn_admin_preview_card": "👁️ Preview User Card",
        "btn_admin_edit_guide_bn": "✏️ Edit BN Guide",
        "btn_admin_edit_guide_en": "✏️ Edit EN Guide",
        "btn_admin_regen_guide": "🔄 Regenerate Guide",
        "btn_admin_set_after_1000": "📊 Set After-1,000 Stats",
        "btn_admin_approve_publish": "✅ Approve & Publish",
        "admin_after_1000_prompt": (
            "📊 <b>Set After-Top-1,000 Stats (Manual Fallback)</b>\n\n"
            "Send: <code>after_1000_count | total_volume_usd</code>\n"
            "Optional 3rd value: <code>after_1000_count | total_volume_usd | ranked_total</code>\n"
            "Example: <code>545 | 286246.85</code> or <code>545 | 286246.85 | 1545</code>\n\n"
            "The bot will calculate per-1,000 reward with Decimal precision and stamp it as admin-entered.\n"
            "Send /cancel to abort."
        ),
        "admin_after_1000_bad_input": (
            "❌ Invalid format. Use <code>count | total_volume</code> with positive numbers "
            "(e.g. <code>545 | 286246.85</code>). Zero or negative values are not allowed."
        ),
        "admin_after_1000_saved": (
            "✅ Saved admin-entered After-Top-1,000 stats: <b>{count}</b> users, "
            "volume <b>{volume}</b>{per_1000_part}."
        ),
        "admin_confirm_delete": "Delete this event? Users will no longer see it.",
        "admin_deleted_ok": "🗑️ Event deleted (kept in DB for audit).",
        "admin_restored_ok": "♻️ Event restored.",
        "admin_hidden_ok": "👁️ Event hidden from users.",
        "admin_unhidden_ok": "👁️ Event is now visible to users again.",
        "admin_approved_ok": "✅ Event approved and published!",
        "admin_stats_text": (
            "📊 <b>Bot Stats</b>\n\n"
            "👥 Total users: <b>{total_users}</b>\n"
            "🔔 Notifications ON: <b>{notif_on_users}</b>\n"
            "🚫 Blocked users: <b>{blocked_users}</b>\n"
            "🟢 Running events: <b>{running_events}</b>\n"
            "⚠️ Needs review: <b>{review_events}</b>\n"
            "⏱️ Last check: <b>{last_check}</b>"
        ),
        # Manage Admins (§11.2)
        "admin_manage_title": "👥 <b>Manage Admins</b>\nCurrent admins:",
        "btn_add_admin": "➕ Add Admin",
        "btn_remove_admin": "❌ Remove {label}",
        "admin_ask_target": (
            "Send the username (<code>@username</code>) OR the numeric Telegram user ID "
            "of the new admin.\nSend /cancel to abort."
        ),
        "admin_username_not_started": (
            "That user has not started the bot yet. Ask them to press /start first, "
            "then send their numeric User ID instead."
        ),
        "admin_invalid_target": "Invalid input. Send @username or a numeric Telegram User ID.",
        "admin_confirm_appoint": (
            "Appoint this user as Admin?\n"
            "User ID: <code>{user_id}</code>\n"
            "Username: {username}"
        ),
        "admin_appointed_ok": "✅ User <code>{user_id}</code> is now an admin.",
        "admin_appointed_notice": "You are now an admin of this bot.",
        "admin_removed_ok": "✅ Admin <code>{user_id}</code> removed.",
        "admin_cannot_remove_owner": "Cannot remove the owner.",
        # Edit Details (§11.5)
        "admin_edit_pick_field": (
            "✏️ <b>Edit Event Details</b>\n"
            "Fields marked 🔒 are locked against auto-checker overwrites.\n"
            "Choose a field to edit:"
        ),
        "admin_edit_pick_lang": "Choose language to edit for <b>{field}</b>:",
        "admin_edit_send_value": (
            "Send the new value for <b>{field}</b> ({lang_label}).\n"
            "{hint}\n"
            "Send /cancel to abort."
        ),
        "admin_edit_saved": "✅ Saved and locked <b>{field}</b> ({lang_label}) 🔒.",
        "admin_rank_sum_error": (
            "❌ Refused: rank table rewards sum to <b>{actual}</b>, which does not match "
            "the stated prize pool <b>{expected}</b>. Please fix the amounts and resend."
        ),
        # Manual Add Wizard (§11.6)
        "wiz_cancelled": "❌ Cancelled.",
        "wiz_step_1": "➕ <b>Add Event (Step 1/13)</b>\nChoose Category:",
        "wiz_step_2": "➕ <b>Add Event (Step 2/13)</b>\nChoose Sub-category:",
        "wiz_step_3": "➕ <b>Add Event (Step 3/13)</b>\nChoose Event Type:",
        "wiz_step_4": (
            "➕ <b>Add Event (Step 4/13)</b>\n"
            "Enter the <b>Title in Bengali</b>:\n"
            "Example: <code>স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬</code>"
        ),
        "wiz_step_5": (
            "➕ <b>Add Event (Step 5/13)</b>\n"
            "Enter the <b>Title in English</b>:\n"
            "Example: <code>Spot Trading Tournament Season 16</code>"
        ),
        "wiz_step_6": (
            "➕ <b>Add Event (Step 6/13)</b>\n"
            "Enter <b>Start date/time (UTC)</b>:\n"
            "Format: <code>YYYY-MM-DD HH:MM UTC</code>\n"
            "Example: <code>2026-12-10 10:00 UTC</code>"
        ),
        "wiz_step_7": (
            "➕ <b>Add Event (Step 7/13)</b>\n"
            "Enter <b>End date/time (UTC)</b> (must be after start):\n"
            "Format: <code>YYYY-MM-DD HH:MM UTC</code>\n"
            "Example: <code>2026-12-17 10:00 UTC</code>"
        ),
        "wiz_step_8": (
            "➕ <b>Add Event (Step 8/13)</b>\n"
            "Enter <b>Prize Pool</b> (amount + token symbol):\n"
            "Example: <code>400 BNB</code> or <code>1,000,000 STRN</code>"
        ),
        "wiz_step_9_spot": (
            "➕ <b>Add Event (Step 9/13 — Spot Details)</b>\n"
            "Send Spot fields in this format (one per line):\n"
            "<code>pairs: ETH/USDC, SIGN/USDT\n"
            "min_volume: 500 USD\n"
            "ranks:\n"
            "1st | 4 BNB\n"
            "2nd | 3.2 BNB\n"
            "3rd-1000th | 392.8 BNB</code>\n"
            "<i>Note: rank rewards must sum to the prize pool!</i>"
        ),
        "wiz_step_9_alpha_trading": (
            "➕ <b>Add Event (Step 9/13 — Alpha Trading Details)</b>\n"
            "Send fields (one per line):\n"
            "<code>token: STRN\n"
            "rounds: 2\n"
            "pool_per_round: 1,000,000 STRN\n"
            "per_winner: 500 STRN\n"
            "winners_count: 2000\n"
            "early_bird: Day 1-2: 2.0x, Day 3-4: 1.8x, Day 5: 1.5x, Day 6: 1.3x, Day 7: 1.0x</code>"
        ),
        "wiz_step_9_alpha_points": (
            "➕ <b>Add Event (Step 9/13 — Alpha Points Details)</b>\n"
            "Send fields (one per line):\n"
            "<code>token: CYS\n"
            "event_kind: Airdrop\n"
            "threshold: 245\n"
            "cost_points: 15\n"
            "allocation: 60 CYS\n"
            "drop_rule: -5 points every 5 minutes</code>"
        ),
        "wiz_step_9_defi": (
            "➕ <b>Add Event (Step 9/13 — DeFi Details)</b>\n"
            "Send fields (one per line):\n"
            "<code>vault_name: Plume nFXCF\n"
            "protocol: Plume / Nest\n"
            "deposit_token: USDC\n"
            "min_deposit: 100 USDC\n"
            "apy: ~10% APY\n"
            "lock_period: 60 days\n"
            "redemption: Monthly; 45-90 days (instant 0.15% fee)</code>"
        ),
        "wiz_step_9_booster": (
            "➕ <b>Add Event (Step 9/13 — Booster Details)</b>\n"
            "Send project info first:\n"
            "<code>project: Project Name\n"
            "token: TKN\n"
            "threshold: 61 Alpha Points (checked, not spent)\n"
            "vesting: Locked until project unlock</code>\n"
            "Then send each quest in a separate message, and send /done when finished."
        ),
        "wiz_step_9_booster_quests": (
            "Send a quest (e.g. <code>Swap $50 on BNB Chain — verified on-chain</code>), "
            "or send /done when finished (at least 1 quest required)."
        ),
        "wiz_step_10": (
            "➕ <b>Add Event (Step 10/13)</b>\n"
            "Enter <b>How to Join in Bengali</b> (numbered steps):\n"
            "Example:\n<code>১. ল্যান্ডিং পেজে [Join Now] ক্লিক করুন\n২. যোগ্য পেয়ারে ট্রেড করুন</code>"
        ),
        "wiz_step_11": (
            "➕ <b>Add Event (Step 11/13)</b>\n"
            "Enter <b>How to Join in English</b> (numbered steps):\n"
            "Example:\n<code>1. Click [Join Now] on the event page\n2. Trade eligible pairs</code>"
        ),
        "wiz_step_12": (
            "➕ <b>Add Event (Step 12/13)</b>\n"
            "Enter the <b>Official Binance Link</b>:\n"
            "Must start with <code>https://www.binance.com/</code> or <code>https://web3.binance.com/</code>."
        ),
        "wiz_step_13_preview": (
            "➕ <b>Preview (Step 13/13 — {lang_label})</b>\n"
            "Check everything carefully before publishing:\n\n{preview}"
        ),
        "wiz_btn_preview_en": "🇬🇧 Preview English",
        "wiz_btn_preview_bn": "🇧🇩 Preview Bengali",
        "wiz_bad_date": "Invalid date format. Use <code>YYYY-MM-DD HH:MM UTC</code> (e.g. <code>2026-12-10 10:00 UTC</code>).",
        "wiz_end_before_start": "End date/time must be AFTER the start date/time. Please try again.",
        "wiz_ended_warn": (
            "⚠️ <b>Warning: This event has ALREADY ENDED!</b>\n"
            "End time: <code>{end_time}</code>\n\n"
            "Default action is <b>Cancel</b>. If you explicitly confirm adding it, it will be stored "
            "as <b>Ended</b> (visible up to 20 days after end, then cleared + tombstoned; no new-event notification)."
        ),
        "btn_wiz_ended_cancel": "❌ Cancel (Default)",
        "btn_wiz_ended_confirm": "⚠️ Yes, Add Ended Event",
        "wiz_bad_pool": "Please include BOTH amount and token symbol (e.g. <code>400 BNB</code>).",
        "wiz_bad_url": "Invalid link. Must start with <code>https://www.binance.com/</code> or <code>https://web3.binance.com/</code>.",
        "wiz_need_quest": "Please add at least 1 quest before sending /done.",
        "wiz_published": "✅ Manual event published and users notified!",
        "wiz_validation_failed": "❌ Validation failed:\n{errors}",
        # Tools / Alerts / Details exact Section 17 button labels & UI strings (v2.1.0)
        "home_tools": "Tools",
        "home_alerts": "Alerts",
        "home_details": "Details",
        "tools_price": "💲 Price",
        "tools_chart": "📈 Chart",
        "tools_hourly": "🕐 Hourly Volume",
        "tools_search": "🔍 Search",
        "tools_info": "ℹ️ Info",
        "tools_top": "🚀 Top/Losers",
        "alerts_price": "🔔 Price Alert",
        "alerts_whale": "🐋 Whale Alert",
        "alerts_spike": "⚡ Spike Alert",
        "alerts_mine": "📋 My Alerts",
        "details_airdrops": "🪂 Airdrops",
        "details_upcoming": "📅 Upcoming",
        "details_project": "🧩 Project",
        "details_backers": "🏦 Backers",
        "details_unlocks": "🔓 Unlocks",
        "common_back": "⬅️ Back",
        "common_home": "🏠 Home",
        "common_cancel": "✖️ Cancel",
        "common_refresh": "🔄 Refresh",
        "common_next": "➡️ Next",
        "common_prev": "⬅️ Previous",
        "pick_type_token": "⌨️ Type token name",
        "alert_new": "➕ New Alert",
        "alert_on": "✅ On",
        "alert_off": "⏸️ Off",
        "alert_edit": "✏️ Edit",
        "alert_delete": "🗑️ Delete",
        "price_above": "⬆️ When it goes above",
        "price_below": "⬇️ When it falls below",
        "whale_buy": "🟢 Buy only",
        "whale_sell": "🔴 Sell only",
        "whale_both": "🔁 Buy and Sell",
        "spike_up": "⬆️ Up only",
        "spike_down": "⬇️ Down only",
        "spike_both": "🔁 Both ways",
        "set_price_alert": "🔔 Set Price Alert",
        "unlock_remind": "⏰ Remind me",
        "btn_save": "✅ Save",
        "btn_search_again": "🔍 Search again",
        "btn_search_wider": "🌐 Search wider (CoinGecko)",
        "btn_alert_repeat_once": "1️⃣ One-time",
        "btn_alert_repeat_yes": "🔁 Repeat",
        "btn_edit_amount": "✏️ Edit amount",
        "btn_edit_side": "✏️ Edit side",
        "btn_edit_tokens": "✏️ Edit tokens",
        "btn_add_token": "➕ Add token",
        "listing_alpha_listed": "🟡 Listed on Binance Alpha",
        "listing_spot_listed": "🟢 Listed on Binance Spot",
        "listing_neither": "⚪ Not listed on Binance Alpha/Spot",
        "listing_alpha_unknown": "❔ Binance Alpha listing could not be verified right now",
        "listing_spot_unknown": "❔ Binance Spot listing could not be verified right now",
        "listing_both_unknown": "❔ Binance Alpha/Spot listing could not be verified right now",
        "chart_unavailable_token": "📈 No verified source has chart data for <b>{symbol}</b> right now.",
        "hourly_unavailable_token": "🕐 No verified source has hourly volume data for <b>{symbol}</b> right now.",
        "price_alert_no_feed": "❌ No verified price source currently covers <b>{symbol}</b>, so a Price Alert cannot run for it.",
        "price_alert_price_temp_unavailable": "⚠️ Current price could not be fetched right now (a feed exists — tracking starts automatically once live).",
        "whale_no_feed": "ℹ️ Whale / large-trade data is not available for <b>{symbol}</b> on any verified CEX or DEX source right now.\nTry <b>🔔 Price Alert</b> or <b>⚡ Spike Alert</b> instead.",
        "spike_no_feed": "❌ No verified candle or volume feed currently covers <b>{symbol}</b>, so a Spike Alert cannot run for it.",
        "whale_edit_side_prompt": "🐋 <b>Choose Trade Side — {symbol}</b>\nMinimum: <b>{amount}</b>",
        "whale_edit_tokens_prompt": "🐋 <b>Watched Tokens ({count})</b>\nTap a token to remove it, or tap <b>➕ Add token</b> / <b>🔍 Search</b> to add another token:",
        "whale_tokens_saved": "✅ Whale Alert tokens updated ({count} watched).",
        "btn_turn_off": "⏸️ Turn off",
        "btn_turn_on": "✅ Turn on",
        "btn_done_tokens": "✅ Done",
        "btn_confirm_delete": "🗑️ Yes, delete",
        "btn_admin_source_health": "🩺 Source Health",
        "btn_admin_curated_details": "🗂️ Curated Details",
        "btn_admin_kill_switches": "🔌 Kill Switches",
        "section_unavailable": "🛠️ <b>{section}</b> is temporarily unavailable for maintenance. Event sectors and Premium continue working normally.",
        "tools_menu_title": "🧰 <b>Tools</b>\nChoose a market tool below:",
        "alerts_menu_title": "🔔 <b>Alerts</b>\nManage your personal Price, Whale & Spike alerts:",
        "details_menu_title": "📚 <b>Details</b>\nExplore verified Airdrops, Upcoming, Project, Backers & Unlocks:",
        "token_pick_prompt": "🔥 <b>Popular / moving tokens worldwide</b>\nChoose a token below, or tap <b>🔍 Search</b> to find any token:",
        "token_pick_prompt_alpha": "🔥 <b>Popular / moving tokens worldwide</b>\nChoose a token below, or tap <b>🔍 Search</b> to find any token:",
        "search_prompt": "🔍 Type a token name, symbol or contract address\nExample: BNB, Ethereum, 0x8888...",
        "search_results_header": "Found {n} matches:",
        "search_suggest_multi": "❌ No token named \"<code>{typed}</code>\".\nDid you mean one of these?",
        "search_suggest_single": "❌ No token named \"<code>{typed}</code>\".\nDid you mean \"<b>{sym} ({name})</b>\"?",
        "search_no_match": "❌ No token found named \"<code>{typed}</code>\".\nCheck the name and search again, or pick a popular token below.",
        "search_contract_no_match": "❌ No token found for contract \"<code>{typed}</code>\".\nPlease re-check the full contract address and search again, or pick a popular token below.",
        "search_not_found": "❌ No matching token found for <code>{query}</code>.\nTry a symbol (e.g. STRN), name (e.g. Predict), or full contract address (0x...).",
        "search_invalid": "⚠️ Please type a valid token symbol, name, or contract address (1–120 characters).",
        "data_load_failed": "⚠️ Live data could not be loaded right now. Please try again shortly.",
        "token_not_found": "❌ Token not found. Try <b>🔍 Search</b> to look it up by symbol or contract.",
        "token_offline_badge": "⚠️ Status: Offline / Delisted (last known data)",
        "chart_empty": "⚠️ No chart candle history is available for <b>{symbol}</b> ({interval}) yet.",
        "hourly_short_history": "<i>Short history (&lt;6 complete hours) — multiple not computed.</i>",
        "hourly_unit_note": "<i>Note: volume bars scaled to match Binance Alpha 24h volume unit.</i>",
        "alerts_master_summary": "Price Alert: {p} · Whale Alert: {w} · Spike Alert: {s}",
        "price_alert_empty": "🔔 <b>Price Alerts</b>\nYou have no price alerts set yet. Tap <b>➕ New Alert</b> to create one.",
        "price_alert_dir_prompt": "🔔 <b>New Price Alert — {symbol}</b>\nCurrent price: <b>{current}</b>\n\nChoose alert direction:",
        "price_alert_target_prompt": "🔔 <b>{symbol}</b> (now <b>{current}</b>)\nDirection: <b>{direction}</b>\n\nType your target price in USD (e.g. <code>{example}</code>):",
        "price_alert_invalid_target": "⚠️ Please enter a positive target price different from the current price (e.g. <code>0.07</code> or <code>125.50</code>).",
        "price_alert_already_beyond": "⚠️ Note: price is already beyond your target — this alert will fire on the next check.",
        "price_alert_saved": "✅ Price Alert saved!\n{summary}",
        "whale_alert_empty": "🐋 <b>Whale Alerts</b>\nNo whale alert configured yet. Tap <b>➕ New Alert</b> to set your minimum USDT trade amount.",
        "whale_amount_prompt": "🐋 <b>Whale Alert — {symbol}</b>\nType minimum trade size in USDT (e.g. <code>10000</code>, minimum $1,000):",
        "whale_amount_invalid": "⚠️ Please enter a valid USDT amount of at least $1,000 (max $100,000,000).",
        "whale_side_prompt": "🐋 <b>Whale Alert — {symbol}</b>\nMinimum: <b>{amount}</b>\nChoose which trade side to alert on:",
        "whale_saved": "✅ Whale Alert saved!\n{summary}",
        "spike_alert_empty": "⚡ <b>Spike Alerts</b>\nNo spike alert configured yet. Tap <b>➕ New Alert</b> to set your percent move & volume rule.",
        "spike_pct_prompt": "⚡ <b>Spike Alert — {symbol}</b>\nType minimum percent move (e.g. <code>5</code> for 5%, range 1–500):",
        "spike_pct_invalid": "⚠️ Please enter a percent between 1 and 500 (e.g. <code>5</code> or <code>12.5</code>).",
        "spike_window_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}%)\nChoose time window:",
        "spike_mult_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}% / {window})\nType minimum volume multiple vs normal median (e.g. <code>3</code> for 3x, or <code>1</code> for price-only):",
        "spike_mult_invalid": "⚠️ Please enter a volume multiple between 1 and 100 (e.g. <code>3</code> or <code>1</code>).",
        "spike_dir_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}% / {window} / {mult}x)\nChoose direction:",
        "spike_saved": "✅ Spike Alert saved!\n{summary}",
        "my_alerts_empty": "📋 <b>My Alerts</b>\nYou have no alerts set yet.\n<i>Note: if an alert feature becomes Premium-locked, saved alerts pause safely without deletion and resume automatically once unlocked.</i>",
        "alert_deleted": "🗑️ Alert deleted.",
        "alert_confirm_delete": "⚠️ Delete this alert permanently?",
        "airdrops_empty": "🪂 <b>Recent Alpha Airdrops</b>\n\nNo verified airdrop history available yet.",
        "upcoming_empty": "📅 <b>Upcoming</b>\n\nNo upcoming TGE / sale / listing announced yet.",
        "unlock_reminder_saved": "⏰ Reminder set! We will notify you 24 hours before the <b>{symbol}</b> unlock ({date}).",
        "unlock_no_future": "ℹ️ No upcoming future unlock date is available for a reminder.",
        "tad_stale_screen": "ℹ️ That button is from an earlier screen. Please choose from the fresh menu below:",
        "tad_rate_limited": "⏳ Please slow down a moment before requesting another lookup or chart.",
        "coingecko_attr": "Data: CoinGecko",
    },
    "bn": {
        # Navigation & Main Menu
        "main_menu_title": (
            "📊 <b>বাইন্যান্স ইভেন্ট ট্র্যাকার</b>\n"
            "যাচাইকৃত বাইন্যান্স ইভেন্ট দেখতে নিচের যেকোনো ক্যাটাগরি বেছে নিন:"
        ),
        "main_menu_all_hidden": (
            "📊 <b>বাইন্যান্স ইভেন্ট ট্র্যাকার</b>\n"
            "বর্তমানে কোনো ইভেন্ট ক্যাটাগরি দেখানো হচ্ছে না। অনুগ্রহ করে পরে আবার দেখুন।"
        ),
        "cat_hidden_notice": "ℹ️ এই ক্যাটাগরিটি বর্তমানে দেখানো হচ্ছে না। আপডেট করা মেনু নিচে দেওয়া হলো:",
        "btn_main_menu": "🏠 মূল মেনু",
        "btn_back": "⬅️ পেছনে",
        "btn_back_to_list": "⬅️ তালিকায় ফিরুন",
        "btn_refresh": "🔄 রিফ্রেশ",
        "btn_official_link": "📢 অফিসিয়াল পেজ",
        "btn_how_to_join_guide": "📘 কীভাবে অংশ নেবেন ও আয় করবেন",
        "btn_reward_calculator": "🧮 রিওয়ার্ড ক্যালকুলেটর",
        "btn_bme_advisor": "🤖 BME Advisor",
        "btn_alpha_volume_calc": "⚖️ ইফেক্টিভ ভলিউম ক্যালকুলেটর",
        "alpha_calc_vol_prompt": (
            "⚖️ <b>ইফেক্টিভ ভলিউম ক্যালকুলেটর</b> — {event_label}\n\n"
            "তোমার <b>আসল কেনার (purchase) volume</b> কত USD লিখো:\n"
            "<i>উদাহরণ: 1000 বা ৫,০০০ (শুধু কেনার পরিমাণ, শুধু সংখ্যা লিখো)</i>"
        ),
        "alpha_calc_day_prompt": (
            "⚖️ <b>ইফেক্টিভ ভলিউম ক্যালকুলেটর</b> — {event_label}\n"
            "আসল কেনার volume: <b>{vol}</b>\n\n"
            "রাউন্ডের কোন <b>ট্রেডিং দিনে</b> ট্রেড করছো তা বেছে নাও:"
        ),
        "alpha_calc_rising_prompt": (
            "⚖️ <b>ইফেক্টিভ ভলিউম ক্যালকুলেটর</b> — {event_label}\n"
            "আসল কেনার volume: <b>{vol}</b> · {day_label}\n\n"
            "তুমি কি যোগ্য <b>Rising Trader</b>?"
        ),
        "btn_alpha_rising_yes": "✅ হ্যাঁ — Rising Trader",
        "btn_alpha_rising_no": "❌ না — সাধারণ ট্রেডার",
        "alpha_rank_app_only_note": "ℹ️ বাইন্যান্স আলফা ট্রেডিং-এর Top 2,000 কাটঅফ পাবলিকলি প্রকাশ করে না। তোমার র‍্যাংক শুধুমাত্র Binance App-এ দেখা যায়।",
        "btn_calc_again": "🔄 আবার হিসাব",
        "btn_calc_other_events": "📋 ইভেন্ট তালিকা",
        "btn_back_to_event": "⬅️ ইভেন্টে ফিরুন",
        "calc_home_choose": "🧮 <b>কোন ইভেন্টের হিসাব করবে?</b>",
        "calc_home_empty": "🧮 <b>রিওয়ার্ড ক্যালকুলেটর</b>\n\nএখন কোনো Spot ইভেন্ট চলছে না।",
        "calc_stale_event": "⚠️ এই ইভেন্টটি এখন আর চলছে না বা উপলব্ধ নেই। আপডেট তালিকা নিচে দেওয়া হলো:",
        "calc_not_ready": "⏳ এই ইভেন্টের লিডারবোর্ড ডেটা এখনো প্রস্তুত হয়নি। পরবর্তী লিডারবোর্ড আপডেটের পর আবার দেখো।",
        "calc_ended_no_data": "⚪ ইভেন্টটি শেষ হয়ে গেছে এবং চূড়ান্ত লিডারবোর্ড ডেটা পাওয়া যায়নি।",
        "calc_prompt": (
            "🧮 <b>রিওয়ার্ড ক্যালকুলেটর</b> — {event_label}\n\n"
            "তোমার মোট volume কত USD?\n"
            "<i>উদাহরণ: 5000 বা ৫,০০০ (শুধু সংখ্যা লিখুন)</i>"
        ),
        "calc_invalid_input": "⚠️ অনুগ্রহ করে USD-এ একটি সঠিক ধনাত্মক সংখ্যা লিখুন (যেমন: 5000 বা ৫,০০০)।",
        "calc_too_large": "⚠️ এই volume অনেক বেশি মনে হচ্ছে। অনুগ্রহ করে বাস্তবসম্মত USD volume লিখুন।",
        "calc_session_timeout": "⏱️ ক্যালকুলেটর সেশনের সময় শেষ — ইভেন্টে ফিরে আসা হয়েছে।",
        "btn_leaderboard": "🏆 লিডারবোর্ড",
        "btn_settings": "⚙️ প্রোফাইল / সেটিংস",
        "btn_cancel": "❌ বাতিল",
        "btn_confirm": "✅ হ্যাঁ",
        "btn_no": "❌ না",
        "btn_yes_delete": "✅ হ্যাঁ",
        "btn_publish": "✅ হ্যাঁ",
        "btn_edit_step": "✏️ ধাপ এডিট করুন",
        "btn_open_event": "🔎 বিস্তারিত দেখুন",
        "official_link_reply": "📢 <b>অফিসিয়াল বাইন্যান্স পেজ:</b>\n{url}",
        "text_fallback_note": "ইভেন্ট দেখতে নিচের মেনু বাটনগুলো ব্যবহার করুন:",
        "rate_limit_paused_notice": (
            "⏳ একটু ধীরে চেষ্টা করো! তুমি এক মিনিটে অতিরিক্ত বাটন/মেসেজ পাঠিয়েছ। "
            "অনুগ্রহ করে <b>{duration}</b> অপেক্ষা করে আবার চেষ্টা করো।"
        ),
        "rate_limit_owner_alert": (
            "🛡️ <b>রেট লিমিট ২৪ ঘণ্টার পেনাল্টি চালু হয়েছে</b>\n\n"
            "• User ID: <code>{user_id}</code>\n"
            "• Username: {username}\n"
            "• ভায়োলেশন সংখ্যা: <b>{violations}</b>\n"
            "• পদক্ষেপ: ২৪ ঘণ্টার জন্য পজ করা হয়েছে (নোটিফিকেশন চালু আছে)।"
        ),
        # Categories & Subcategories
        "cat_binance_internal": "🏦 বাইন্যান্স ইন্টারনাল",
        "cat_binance_web3": "🌐 বাইন্যান্স ওয়েব৩",
        "cat_binance_alpha": "⚡ বাইন্যান্স আলফা",
        "choose_subcategory": "<b>{category}</b>\nসাব-ক্যাটাগরি বেছে নিন:",
        "event_list_header": (
            "<b>{subcategory}</b>\n"
            "বিস্তারিত দেখতে যেকোনো ইভেন্টে ট্যাপ করুন।\n"
            "<i>চলমান ইভেন্টগুলো আগে দেখানো হয়েছে (যা আগে শেষ হবে তা শীর্ষে)।</i>"
        ),
        "no_events": (
            "<b>{subcategory}</b>\n\n"
            "এই মুহূর্তে কোনো চলমান বা সাম্প্রতিক ইভেন্ট নেই। আবার দেখতে 🔄 রিফ্রেশ চাপুন।"
        ),
        "refreshed_toast": "রিফ্রেশ সম্পন্ন!",
        "event_not_found": "এই ইভেন্টটি এখন আর উপলব্ধ নেই।",
        # Status labels
        "status_running": "🟢 চলমান",
        "status_upcoming": "🟡 আসন্ন",
        "status_ended": "⚪ শেষ হয়েছে",
        "status_hidden": "👁️ লুকানো",
        "status_deleted": "🗑️ ডিলিটেড",
        "status_needs_review": "⚠️ রিভিউ প্রয়োজন",
        "ended_prefix": "শেষ",
        "ends_label": "শেষ",
        "starts_label": "শুরু",
        # Shared labels & disclaimers
        "not_published": "প্রকাশ করা হয়নি",
        "translation_pending": "অনুবাদ অপেক্ষমাণ",
        "label_season": "সিজন",
        "label_status": "স্ট্যাটাস",
        "label_period": "সময়কাল",
        "label_pairs": "যোগ্য ট্রেডিং পেয়ার",
        "label_min_volume": "সর্বনিম্ন ভলিউম",
        "label_who_can_join": "কারা অংশ নিতে পারবে",
        "label_how_to_join": "কীভাবে অংশ নেবেন",
        "label_prize_pool": "প্রাইজ পুল",
        "label_main_ranks": "মূল র‍্যাংক টেবিল",
        "label_sprint_rounds": "স্প্রিন্ট রাউন্ড",
        "label_proportional_formula": "প্রপোরশনাল পুল হিসাব",
        "label_leaderboard_top10": "লাইভ লিডারবোর্ড (শীর্ষ ১০)",
        "label_total_participants": "মোট যোগ্য অংশগ্রহণকারী",
        "label_total_volume": "মোট ভলিউম",
        "label_distribution": "রিওয়ার্ড বিতরণ ও মেয়াদ",
        "label_official_source": "অফিসিয়াল বাইন্যান্স সূত্র",
        "label_last_updated": "সর্বশেষ আপডেট",
        "leaderboard_not_published_yet": "লিডারবোর্ড এখনো প্রকাশিত হয়নি",
        "leaderboard_not_published_by_binance": "বাইন্যান্স লিডারবোর্ড প্রকাশ করেনি",
        # Spot Trading Tournament Short Card labels
        "spot_after_1000_not_published": "Top 1,000-এর পরে: Binance এখনো প্রকাশ করেনি",
        "label_after_1000": "Top 1,000-এর পরে",
        "spot_after_1000_users": "{count} জন ব্যবহারকারী",
        "spot_ranked_suffix": " (মোট র‍্যাংকড অংশগ্রহণকারী: {ranked})",
        "spot_under_1000_notice": "এখনো 1,000 বা তার কম র‍্যাংকড অংশগ্রহণকারী ({ranked} জন র‍্যাংকড অংশগ্রহণকারী)",
        "spot_admin_entered_suffix": " (অ্যাডমিন প্রদত্ত)",
        "label_after_1000_volume": "তাদের মোট ভলিউম",
        "label_per_1000_volume": "প্রতি 1,000 ভলিউমে",
        "spot_cap_suffix": " (সর্বোচ্চ {cap} {token} প্রতি ব্যবহারকারী)",
        "label_leaderboard_updated": "লিডারবোর্ড আপডেট",
        "label_tier_cutoffs": "টিয়ার কাটঅফ (ন্যূনতম ভলিউম)",
        "label_official_link": "অফিসিয়াল Binance লিংক",
        # Team Tournament labels
        "label_team_pool": "ডায়নামিক প্রাইজ পুল",
        "label_team_split": "টিম রিওয়ার্ড বিভাজন",
        "label_volume_multipliers": "ভলিউম ওয়েটিং",
        # Alpha Trading labels
        "label_token": "টোকেন",
        "label_round": "রাউন্ড",
        "label_where_to_trade": "কোথায় ট্রেড করবেন",
        "label_what_counts": "কী গণনা হবে",
        "label_early_bird": "আর্লি বার্ড বুস্ট মাল্টিপ্লায়ার",
        "label_rising_trader": "রাইজিং ট্রেডার বুস্ট",
        "label_pool_per_round": "প্রতি রাউন্ডের প্রাইজ পুল",
        "label_per_winner": "প্রতি বিজয়ীর রিওয়ার্ড",
        "label_winners_count": "বিজয়ীর সংখ্যা",
        "label_claim_info": "ক্লেইম পদ্ধতি ও সময়সীমা",
        "alpha_trading_cutoff_warning": (
            "⚠️ <b>সতর্কতা:</b> বাইন্যান্স শীর্ষ ২,০০০ কাটঅফ ভলিউম প্রকাশ করে না। "
            "এই বট সঠিক কত ভলিউম লাগবে তা বলতে পারে না এবং কোনো অনুমানকে তথ্য হিসেবে দেখাবে না।"
        ),
        # Alpha Points labels
        "label_event_kind": "ধরন",
        "label_threshold": "ফেজ ১ থ্রেশহোল্ড",
        "label_current_threshold": "বর্তমান লাইভ থ্রেশহোল্ড",
        "label_cost_points": "ক্লেইম খরচ (পয়েন্ট)",
        "label_allocation": "প্রতি ক্লেইমে বরাদ্দ",
        "label_confirm_window": "কনফার্ম সময়সীমা",
        "label_threshold_drop": "থ্রেশহোল্ড কমার নিয়ম",
        "label_claim_window": "ক্লেইম সময়কাল",
        "label_remaining_pool": "অবশিষ্ট পুল",
        "label_how_to_claim": "কীভাবে ক্লেইম করবেন",
        "alpha_points_explainer_title": "আলফা পয়েন্টস কী?",
        "alpha_points_explainer": (
            "প্রতিদিন ২৩:৫৯:৫৯ UTC-তে স্ন্যাপশট নেওয়া হয় (রোলিং ১৫ দিনের উইন্ডো)। "
            "ব্যালেন্স পয়েন্ট: $100–999 = ১/দিন, $1k–9.9k = ২/দিন, $10k–99.9k = ৩/দিন, "
            "$100k+ = ৪/দিন। ভলিউম পয়েন্ট (শুধু আলফা ক্রয়; ব্যালেন্স ≥$100 হতে হবে): "
            "$2 = ১ পয়েন্ট, দ্বিগুণ হলে +১ পয়েন্ট ($1,024 = ১০ পয়েন্ট)। ক্লেইম কনফার্ম করলেই "
            "পয়েন্ট কাটা হয় (সাধারণত ১৫ পয়েন্ট)।"
        ),
        "alpha_points_join_guide_rules": (
            "📌 <b>Binance Alpha Points কীভাবে আয় ও ব্যবহার করবে (যাচাইকৃত নিয়ম):</b>\n"
            "• <b>ব্যালেন্স পয়েন্ট (১–৪/দিন):</b> $100–$999 = 1/দিন · $1k–$9,999 = 2/দিন · $10k–$99,999 = 3/দিন · $100k+ = 4/দিন।\n"
            "• <b>ভলিউম পয়েন্ট (দ্বিগুণ নিয়ম):</b> শুধু Alpha টোকেন কেনায় — $2 = 1 pt, $4 = 2 pts, $8 = 3 pts… প্রতি দ্বিগুণে +1 pt ($1,024 = 10 pts)।\n"
            "• <b>ন্যূনতম $100 ব্যালেন্স:</b> ভলিউম পয়েন্ট পেতে অ্যাকাউন্টে কমপক্ষে $100 ব্যালেন্স থাকতে হবে।\n"
            "• <b>১৫ দিনের রোলিং মেয়াদ:</b> শেষ ১৫ দিনের পয়েন্ট গণনা হয়, পুরনো দিনের পয়েন্ট স্বয়ংক্রিয়ভাবে বাদ যায়।\n"
            "• <b>দৈনিক স্ন্যাপশট:</b> প্রতিদিন 23:59:59 UTC (ভোর ৫:৫৯:৫৯ Dhaka)-এ হিসাব হয়।\n"
            "• <b>কনফার্ম করলে পয়েন্ট কাটে:</b> শুধুমাত্র claim কনফার্ম করলেই খরচ পয়েন্ট কাটা হয়।\n"
            "• <b>টু-ফেজ (Two-phase) ক্লেইম:</b> Phase 1-এ threshold বেশি থাকে; Phase 2-এ threshold কমে (slot থাকা সাপেক্ষে)।"
        ),
        # DeFi Event labels
        "label_vault_name": "ভল্ট",
        "label_protocol": "প্রোটোকল",
        "label_deposit_token": "ডিপোজিট টোকেন",
        "label_min_deposit": "সর্বনিম্ন ডিপোজিট",
        "label_apy": "APY (আনুমানিক, পরিবর্তনশীল)",
        "label_reward_sharing": "রিওয়ার্ড পুল ও বণ্টন",
        "label_hold_lock": "হোল্ড / লক সময়কাল",
        "label_redemption": "⚠️ রিডেম্পশন নিয়ম ও সময়",
        "label_receipt_token": "রিসিপ্ট টোকেন",
        "label_participants": "অংশগ্রহণকারী",
        "label_total_deposited": "মোট ডিপোজিট (অন-চেইন)",
        "label_est_reward_per_user": "আনুমানিক রিওয়ার্ড / অংশগ্রহণকারী",
        "label_how_to_subscribe": "কীভাবে সাবস্ক্রাইব করবেন",
        "onchain_estimate_label": "অন-চেইন অনুমান, বাইন্যান্সের অফিসিয়াল সংখ্যা নয়",
        "onchain_not_available": "অংশগ্রহণকারীর সংখ্যা এখনো উপলব্ধ নয়",
        "defi_caveats": (
            "ℹ️ অন-চেইন অনুমান, বাইন্যান্সের অফিসিয়াল সংখ্যা নয়। সরাসরি ডিপোজিটররাও "
            "গণনায় থাকে; একজন ব্যবহারকারীর একাধিক ওয়ালেট আলাদাভাবে গণনা হয়; বার্ন লগ থেকে "
            "বের হয়ে যাওয়া ব্যবহারকারী বাদ দেওয়া সম্ভব নয়।"
        ),
        "defi_risk_warning": (
            "⚠️ <b>ঝুঁকি সতর্কতা:</b> মূলধন (Principal) সুরক্ষিত নয়। ক্ষতি হতে পারে "
            "(মার্কেট, ক্রেডিট, লিকুইডিটি এবং স্মার্ট-কন্ট্রাক্ট ঝুঁকি)। সাবস্ক্রাইব করার আগে "
            "লক ও রিডেম্পশন শর্তাবলি ভালোভাবে পড়ুন।"
        ),
        # Booster Campaign labels
        "label_project": "প্রজেক্ট",
        "label_campaign_stages": "ক্যাম্পেইন সপ্তাহ / ধাপ",
        "label_alpha_threshold_join": "আলফা পয়েন্টস থ্রেশহোল্ড",
        "label_quests": "কোয়েস্ট ও যাচাইকরণ",
        "label_vesting": "ভেস্টিং / লক-আপ সময়সূচি",
        "label_unlock_date": "আনলক তারিখ",
        "label_tge_date": "TGE তারিখ",
        "booster_unlock_unknown": "এখনো ঘোষিত হয়নি — প্রজেক্ট সিদ্ধান্ত নেবে",
        "booster_claim_warning": (
            "⚠️ প্রজেক্ট আনলক না করা পর্যন্ত রিওয়ার্ড লক থাকে। প্রতি সপ্তাহের লক-আপ শেষে "
            "বাইন্যান্স ওয়ালেটে (Discover > Booster বা Rewards) নিজে ম্যানুয়ালি ক্লেইম করতে হবে। "
            "ক্লেইম অন-চেইন প্রক্রিয়া, তাই গ্যাসের জন্য অল্প BNB লাগতে পারে। "
            "এই বট আপনার ব্যক্তিগত কোয়েস্ট অগ্রগতি ট্র্যাক করে না।"
        ),
        # Settings & About
        "settings_title": (
            "⚙️ <b>প্রোফাইল / সেটিংস</b>\n\n"
            "ভাষা: <b>বাংলা</b>\n"
            "নোটিফিকেশন: <b>{notif_state}</b>"
        ),
        "notif_on": "চালু 🔔",
        "notif_off": "বন্ধ 🔕",
        "btn_change_lang": "🌐 ভাষা: বাংলা / English",
        "btn_toggle_notif": "🔔 নোটিফিকেশন: {notif_state}",
        "btn_notif_subscription": "🔔 নোটিফিকেশন সাবস্ক্রিপশন",
        "notif_subs_title": (
            "🔔 <b>নোটিফিকেশন সাবস্ক্রিপশন</b>\n\n"
            "কোন ক্যাটাগরির নোটিফিকেশন চাও তা বেছে নাও (ট্যাপ করে 🟢 ON / 🔴 OFF করো)।\n"
            "<i>কোনো ক্যাটাগরি OFF করলে সেটার কোনো নোটিফিকেশন যাবে না; বটে ইভেন্ট ব্রাউজ করা স্বাভাবিকভাবে চলবে।</i>"
        ),
        "notif_sub_on_confirm": (
            "🟢 <b>{category}</b> নোটিফিকেশন এখন <b>ON</b> আছে।\n"
            "• এখন থেকে এই ক্যাটাগরির ভবিষ্যৎ নোটিফিকেশন পাবে (পুরনো কোনো ব্যাকলগ যাবে না)।"
        ),
        "notif_sub_off_confirm": (
            "🔴 <b>{category}</b> নোটিফিকেশন এখন <b>OFF</b> করা হয়েছে।\n"
            "• এই ক্যাটাগরির কোনো নোটিফিকেশন পাঠানো হবে না।\n"
            "• বটে ইভেন্ট ব্রাউজ করা স্বাভাবিকভাবে চলবে।"
        ),
        "alpha_claim_sub_label": "আলফা ক্লেইম অ্যালার্ট",
        "alpha_claim_sub_on_confirm": (
            "🟢 <b>আলফা ক্লেইম অ্যালার্ট</b> এখন <b>ON</b> আছে।\n"
            "• Alpha Points claim অ্যালার্ট (নতুন তথ্য, live, phase পরিবর্তন, শেষ) আলাদাভাবে পাবে — Binance Alpha ট্রেডিং টগল থেকে স্বাধীন।"
        ),
        "alpha_claim_sub_off_confirm": (
            "🔴 <b>আলফা ক্লেইম অ্যালার্ট</b> এখন <b>OFF</b> করা হয়েছে।\n"
            "• Alpha Points claim-এর কোনো অ্যালার্ট পাঠানো হবে না।\n"
            "• Alpha Trading নোটিফিকেশন এখনো Binance Alpha ক্যাটাগরি টগল অনুযায়ী চলবে।"
        ),
        "btn_about": "ℹ️ আমাদের সম্পর্কে / ডিসক্লেইমার",
        "about_text": (
            "ℹ️ <b>আমাদের সম্পর্কে / ডিসক্লেইমার</b>\n\n"
            "• এই বট অফিসিয়াল বাইন্যান্স পেজ এবং পাবলিক অন-চেইন ব্লকচেইন ডেটা পড়ে।\n"
            "• এটি বাইন্যান্সের অফিসিয়াল বট <b>নয়</b>।\n"
            "• DeFi ইভেন্টের অংশগ্রহণকারীর সংখ্যা <b>অন-চেইন অনুমান, বাইন্যান্সের অফিসিয়াল "
            "সংখ্যা নয়</b>।\n"
            "• এটি শুধুমাত্র তথ্য দেখানোর (read-only) বট। কখনোই সিড ফ্রেজ, প্রাইভেট কি, "
            "ওয়ালেট লগইন বা বাইন্যান্স পাসওয়ার্ড চাইবে না।\n"
            "• অংশগ্রহণের আগে অবশ্যই অফিসিয়াল বাইন্যান্স লিংকে গিয়ে নিজে যাচাই করুন।"
        ),
        # Notifications
        "notif_new_event": (
            "🆕 <b>নতুন বাইন্যান্স ইভেন্ট এসেছে!</b>\n\n"
            "<b>{title}</b>\n"
            "📂 ক্যাটাগরি: {category}\n"
            "🎁 প্রাইজ পুল: {prize_pool}\n"
            "{end_time}\n"
            "📢 {official_url}\n\n"
            "বিস্তারিত দেখতে আপনার মেনু থেকে এই ক্যাটাগরি খুলুন।"
        ),
        "notif_leaderboard": (
            "🏆 <b>লিডারবোর্ড আপডেট হয়েছে!</b>\n\n"
            "<b>{title}</b> লিডারবোর্ড আপডেট হয়েছে — {summary}\n"
            "📢 অফিসিয়াল লিংক: {official_url}\n"
            "সম্পূর্ণ লিডারবোর্ড দেখতে আপনার মেনু থেকে এই ইভেন্ট খুলুন।"
        ),
        "notif_ending_soon": (
            "⏳ <b>ইভেন্ট প্রায় ২৪ ঘণ্টায় শেষ হচ্ছে!</b>\n\n"
            "<b>{title}</b>\n"
            "🎁 প্রাইজ পুল: {prize_pool}\n"
            "{end_time}\n"
            "📢 {official_url}\n\n"
            "বিস্তারিত দেখতে আপনার মেনু থেকে ইভেন্টটি খুলুন।"
        ),
        "notif_ended": (
            "🏁 <b>ইভেন্ট শেষ হয়েছে</b>\n\n"
            "<b>{title}</b> শেষ হয়েছে।\n"
            "{final_summary}\n"
            "📢 {official_url}\n"
            "বিস্তারিত দেখতে আপনার মেনু থেকে ইভেন্টটি খুলুন।"
        ),
        # Admin Panel
        "admin_only_owner": "Only the owner can do that.",
        "owner_menu_title": "👑 <b>ওনার প্যানেল</b>\nরোল: <b>OWNER</b>\nএকটি অপশন বেছে নিন:",
        "admin_menu_title": "🛠️ <b>অ্যাডমিন প্যানেল</b>\nরোল: <b>{role}</b>\nএকটি অপশন বেছে নিন:",
        "btn_admin_panel": "🛠️ অ্যাডমিন প্যানেল",
        "btn_panel_lang": "🌐 ভাষা: বাংলা / English",
        "admin_text_fallback_note": "নিচের প্যানেল বাটনগুলো ব্যবহার করুন:",
        "btn_admin_all_events": "📋 সব ইভেন্ট",
        "btn_admin_needs_review": "⏳ রিভিউ বাকি ({count})",
        "rev_cats_title": "⏳ <b>রিভিউ বাকি ({total})</b>\nফ্ল্যাগ করা ইভেন্টগুলো দেখতে একটি ক্যাটাগরি বেছে নিন:",
        "rev_cat_list_title": "⏳ <b>{category} — রিভিউ বাকি ({count})</b>\nযাচাই, তথ্য সম্পূর্ণ বা পরিচালনা করতে একটি ইভেন্ট বেছে নিন:",
        "rev_cat_empty": "⏳ <b>{category} — রিভিউ বাকি (0)</b>\nএই ক্যাটাগরিতে কোনো ইভেন্ট রিভিউয়ের জন্য বাকি নেই।",
        "rev_card_template": (
            "⚠️ <b>{title}</b>\n"
            "ক্যাটাগরি: <b>{category}</b> · ধরন: <b>{event_type}</b>\n"
            "<b>কারণ:</b> {reason}\n"
            "{official_link}"
        ),
        "rev_link_missing": "🔗 অফিসিয়াল লিংক: <i>সঠিক অফিসিয়াল বাইন্যান্স লিংক পাওয়া যায়নি</i>",
        "btn_rev_complete_publish": "✏️ তথ্য সম্পূর্ণ ও পাবলিশ",
        "btn_rev_publish_now": "✅ এখনই পাবলিশ করুন",
        "btn_rev_hide": "👁️ লুকান",
        "btn_rev_delete": "🗑️ ডিলিট",
        "btn_rev_back": "⬅️ পিছনে",
        "rev_complete_header": (
            "✏️ <b>তথ্য সম্পূর্ণ ও পাবলিশ</b>\n"
            "<b>{title}</b>\n\n"
            "{fields_summary}\n\n"
            "{checklist_block}"
        ),
        "rev_checklist_blocked": "❌ <b>এখনও পাবলিশ করা যাবে না — বাকি সমস্যাগুলো ঠিক করুন:</b>\n{errors}",
        "rev_checklist_ready": "✅ <b>সব প্রি-পাবলিশ চেক সম্পন্ন হয়েছে!</b> পাবলিশ করতে <b>এখনই পাবলিশ করুন</b> ট্যাপ করুন।",
        "rev_published_ok": "✅ ইভেন্টটি পাবলিশ হয়েছে এবং রিভিউ তালিকা থেকে সরানো হয়েছে!",
        "rev_hidden_ok": "👁️ ইভেন্টটি লুকানো হয়েছে এবং রিভিউ তালিকা থেকে সরানো হয়েছে।",
        "rev_deleted_ok": "🗑️ ইভেন্টটি ডিলিট করে রিভিউ তালিকা থেকে সরানো হয়েছে।",
        "admin_notif_pending_review": (
            "⚠️ <b>Pending Review — {sector}</b>\n"
            "📌 {title}\n"
            "❌ সমস্যা: {reason}\n"
            "🕐 এসেছে: {received_time}"
        ),
        "btn_admin_open_review_card": "🔍 রিভিউ: {short_title}",
        "btn_admin_manual_add": "➕ ম্যানুয়ালি ইভেন্ট যোগ করুন",
        "btn_admin_manage_admins": "👥 অ্যাডমিন পরিচালনা",
        "btn_admin_stats": "📊 পরিসংখ্যান",
        "btn_owner_scan_all": "🔍 সব ইভেন্ট চেক করে যোগ করো",
        "btn_admin_error_logs": "🧾 এরর লগ",
        "btn_admin_cat_visibility": "👁️ ক্যাটাগরি দেখানো-লুকানো",
        "btn_admin_feature_control": "🎛️ ফিচার ফ্রি/প্রিমিয়াম",
        "admin_feat_header": (
            "🎛️ <b>ফিচার ফ্রি / প্রিমিয়াম কন্ট্রোল</b>\n\n"
            "প্রভাবিত নন-প্রিমিয়াম ইউজার: <b>{affected}</b>\n"
            "যেকোনো ফিচারে ট্যাপ করে 🔓 Free বা 🔒 Premium পরিবর্তন করুন (কনফার্মেশনসহ):"
        ),
        "admin_feat_confirm": (
            "⚠️ <b>ফিচার পরিবর্তন নিশ্চিত করুন</b>\n\n"
            "• ফিচার: <b>{feature}</b>\n"
            "• পরিবর্তন: <b>{from_state}</b> → <b>{to_state}</b>\n"
            "• প্রভাবিত নন-প্রিমিয়াম ইউজার: <b>{affected}</b>\n"
            "• নোটিফিকেশন: <b>{preview}</b>\n\n"
            "নিশ্চিত করলে সাথে সাথে অ্যাক্সেস আপডেট ও নোটিফিকেশন পাঠানো হবে।"
        ),
        "btn_admin_feat_confirm": "✅ নিশ্চিত ও নোটিফাই করুন",
        "admin_feat_done": (
            "✅ <b>আপডেট হয়েছে: {feature} → {to_state}</b>\n"
            "📣 ব্রডকাস্ট রিপোর্ট — পাঠানো হয়েছে: <b>{sent}</b> | স্কিপ: <b>{skipped}</b> | ব্যর্থ: <b>{failed}</b>"
        ),
        "admin_feat_noop": "ℹ️ কোনো পরিবর্তন প্রয়োজন হয়নি — ফিচারটি ইতিমধ্যেই ওই অবস্থায় আছে।",
        "cat_vis_state_showing": "🟢 দেখানো হচ্ছে",
        "cat_vis_state_hidden": "🔴 লুকানো",
        "admin_cat_vis_header": (
            "👁️ <b>ক্যাটাগরি দেখানো-লুকানো (পাবলিক ইউজার)</b>\n\n"
            "যেকোনো ক্যাটাগরিতে ট্যাপ করে <b>🟢 দেখানো হচ্ছে</b> এবং <b>🔴 লুকানো</b> পরিবর্তন করুন।\n"
            "<i>পরিবর্তন সাথে সাথেই পাবলিক ইউজারদের জন্য কার্যকর হবে। অ্যাডমিন/ওনার ভিউ এবং ব্যাকগ্রাউন্ড আপডেট স্বাভাবিকভাবে চলবে।</i>"
        ),
        "admin_cat_vis_hidden_confirm": (
            "🔴 <b>{category}</b> এখন পাবলিক ইউজারদের জন্য <b>লুকানো (Hidden)</b> হয়েছে।\n"
            "• পাবলিক হোম মেনু, ইভেন্ট তালিকা, বিস্তারিত, জয়েন গাইড ও রিওয়ার্ড ক্যালকুলেটর থেকে সরানো হয়েছে।\n"
            "• এই ক্যাটাগরির ইউজার নোটিফিকেশন বন্ধ থাকবে (কিউ হবে না)।\n"
            "• ব্যাকগ্রাউন্ড ডেটা আপডেট এবং অ্যাডমিন/ওনার ভিউ স্বাভাবিকভাবে চলবে।"
        ),
        "admin_cat_vis_shown_confirm": (
            "🟢 <b>{category}</b> এখন পাবলিক ইউজারদের জন্য <b>দেখানো হচ্ছে (Showing)</b>।\n"
            "• ক্যাটাগরি ও বর্তমান ইভেন্টগুলো সাথে সাথেই আবার দেখা যাবে।\n"
            "• লুকানো সময়ে হওয়া কোনো ইভেন্ট বা আপডেটের পুরনো নোটিফিকেশন পাঠানো হবে না; শুধু ভবিষ্যতের পরিবর্তনে নোটিফিকেশন যাবে।"
        ),
        "btn_event_id_setup": "🆔 ইভেন্ট আইডি সেটআপ",
        "btn_event_id_setup_missing": "🆔 ইভেন্ট আইডি সেটআপ ({count_bn}টি বাকি)",
        "owner_alert_missing_event_id": (
            "🆔 <b>নতুন স্পট টুর্নামেন্টে ইভেন্ট আইডি নেই</b>\n\n"
            "<b>{title}</b>\n"
            "🎁 প্রাইজ পুল: {prize_pool}\n"
            "⏰ শেষ: {end_time}\n"
            "🔗 ল্যান্ডিং পেজ: {landing_url}\n\n"
            "মূল লিডারবোর্ডের রিসোর্স আইডি যোগ করতে নিচের বাটনে ট্যাপ করুন।"
        ),
        "btn_owner_alert_set_event_id": "🆔 ইভেন্ট আইডি সেট করুন: {short_title}",
        "evid_list_missing_header": (
            "🆔 <b>ইভেন্ট আইডি সেটআপ</b> — <b>{count_bn}টি</b> স্পট টুর্নামেন্টে ইভেন্ট আইডি বাকি আছে\n"
            "<i>চলমান ইভেন্ট আগে, তারপর আসন্ন (নতুনগুলো উপরে)। ইভেন্ট আইডি যোগ করতে যেকোনো ইভেন্টে ট্যাপ করুন:</i>"
        ),
        "evid_list_all_set_header": (
            "✅ <b>সব স্পট টুর্নামেন্টে ইভেন্ট আইডি সেট করা আছে!</b>\n"
            "কোনো চলমান বা আসন্ন স্পট টুর্নামেন্টের ইভেন্ট আইডি বাকি নেই।\n\n"
            "{events_summary}\n\n"
            "<i>কোনো ইভেন্টের আইডি দেখতে বা বদলাতে নিচে ট্যাপ করুন।</i>"
        ),
        "evid_list_no_spot_events": (
            "ℹ️ <b>ইভেন্ট আইডি সেটআপ</b>\n\n"
            "এই মুহূর্তে কোনো চলমান বা আসন্ন স্পট ট্রেডিং টুর্নামেন্ট নেই।"
        ),
        "evid_status_not_set": "এখনো সেট করা হয়নি",
        "evid_status_verified": "<code>{rid}</code> (যাচাইকৃত ✅)",
        "evid_status_unverified": "<code>{rid}</code> (অযাচাইকৃত ⚠️)",
        "evid_entry_prompt": (
            "🆔 <b>ইভেন্ট আইডি সেট করুন (Main Leaderboard Resource ID)</b>\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>ল্যান্ডিং পেজ:</b> {landing_url}\n"
            "<b>বর্তমান ইভেন্ট আইডি:</b> {current_status}\n\n"
            "<b>সংক্ষিপ্ত নিয়ম:</b> পিসিতে Chrome-এ ল্যান্ডিং পেজ খুলুন → F12 → Network → <code>summary/list</code> ফিল্টার করুন → <b>Main Reward Pool</b> ক্লিক করুন → <code>list</code>-এর Payload থেকে <code>resourceId</code> কপি করুন।\n"
            "<i>ধাপে ধাপে নির্দেশনা দেখতে নিচের 📖 ইভেন্ট আইডি কোথা থেকে পাবেন বাটনে ট্যাপ করুন।</i>\n\n"
            "এখন <b>শুধু সংখ্যার</b> মূল <code>resourceId</code> পেস্ট করুন (উদাহরণ: <code>100048970</code>)।\n"
            "<i>স্প্রিন্ট রাউন্ডের আইডি দেবেন না।</i>"
        ),
        "evid_full_guide": (
            "📖 <b>ইভেন্ট আইডি (Main Leaderboard Resource ID) কোথা থেকে পাবেন</b>\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>ল্যান্ডিং পেজ:</b> {landing_url}\n\n"
            "১. পিসিতে Chrome ব্রাউজারে উপরের ইভেন্ট ল্যান্ডিং পেজটি খুলুন।\n"
            "২. কীবোর্ডে <b>F12</b> চাপুন এবং <b>Network</b> ট্যাব খুলুন।\n"
            "৩. ফিল্টার বক্সে লিখুন: <code>summary/list</code>\n"
            "৪. পেজ রিলোড করুন এবং <b>\"Main Reward Pool\"</b>-এ ক্লিক করুন।\n"
            "৫. <b>\"list\"</b> রিকোয়েস্টে ক্লিক করে <b>Payload</b> ট্যাব খুলুন।\n"
            "৬. <code>resourceId</code> নম্বরটি কপি করে (শুধু সংখ্যা, যেমন <code>100048970</code>) এখানে পেস্ট করুন।\n\n"
            "<b>মনে রাখবেন:</b> অবশ্যই <b>Main Reward Pool</b>-এর আইডি ব্যবহার করবেন, Sprint Round-এর নয়। মোবাইলে এটি করা কঠিন — পিসি প্রয়োজন। প্রতি সিজনের জন্য একটি আইডি একবারই সেট করতে হয়।"
        ),
        "btn_evid_guide": "📖 ইভেন্ট আইডি কোথা থেকে পাবেন",
        "btn_evid_enter_now": "🆔 এখন ইভেন্ট আইডি দিন",
        "btn_evid_try_another": "🔄 অন্য আইডি চেষ্টা করুন",
        "btn_evid_retry_probe": "🔄 আবার যাচাই করুন",
        "btn_evid_confirm_save": "✅ নিশ্চিত ও সেভ করুন",
        "btn_evid_save_unverified": "⚠️ অযাচাইকৃত হিসেবে সেভ করুন",
        "btn_evid_next_missing": "➡️ পরবর্তী: {short_title}",
        "evid_bad_format_empty": "❌ ইভেন্ট আইডি খালি রাখা যাবে না। শুধু সংখ্যা দিন (উদাহরণ: <code>100048970</code>)। কিছু সেভ হয়নি।",
        "evid_bad_format_not_digits": "❌ অবৈধ ফরম্যাট: ইভেন্ট আইডিতে <b>শুধু ইংরেজি সংখ্যা</b> থাকতে হবে (অক্ষর, স্পেস বা লিংক নয় — উদাহরণ: <code>100048970</code>)। কিছু সেভ হয়নি।",
        "evid_bad_format_out_of_range": "❌ দৈর্ঘ্য সঠিক নয়: ইভেন্ট আইডি ৬–১৫ সংখ্যার হতে হবে (উদাহরণ: <code>100048970</code>)। কিছু সেভ হয়নি।",
        "evid_probing": "🔍 বাইন্যান্সে ইভেন্ট আইডি <code>{rid}</code> যাচাই করা হচ্ছে (১ পেজ প্রোব)…",
        "evid_wrong_id": (
            "❌ <b>এই ইভেন্ট আইডিটি ভুল মনে হচ্ছে:</b> {reason}।\n"
            "অনুগ্রহ করে যাচাই করে অন্য আইডি চেষ্টা করুন।\n\n"
            "<i>কিছু সেভ করা হয়নি।</i>"
        ),
        "evid_reason_http_illegal_param": "বাইন্যান্স এই আইডিটি প্রত্যাখ্যান করেছে (HTTP এরর / অবৈধ প্যারামিটার: {detail})",
        "evid_reason_api_rejected": "বাইন্যান্স API এই আইডিটি গ্রহণ করেনি ({detail})",
        "evid_reason_empty_data": "বাইন্যান্স এই আইডির জন্য কোনো ডেটা ফেরত দেয়নি ({detail})",
        "evid_reason_row_resource_id_mismatch": "প্রাপ্ত লিডারবোর্ড সারির resourceId এই আইডির সাথে মেলেনি ({detail})",
        "evid_warn_zero_eligible_running": "চলমান ইভেন্টে ০ জন যোগ্য/র‍্যাংকড অংশগ্রহণকারী দেখাচ্ছে ({detail}) — আইডি ভুল বা খালি হতে পারে",
        "evid_warn_upcoming_empty": "এখনো ০ জন র‍্যাংকড (আসন্ন ইভেন্ট এখনো শুরু হয়নি)",
        "evid_warn_updated_time_missing": "লিডারবোর্ডের updatedTime নেই বা ০ — আইডি ভুল বা নিষ্ক্রিয় হতে পারে",
        "evid_warn_updated_time_before_start": "লিডারবোর্ডের updatedTime এই ইভেন্ট শুরুর আগের ({detail}) — সম্ভবত অন্য ইভেন্টের আইডি",
        "evid_warn_updated_time_after_end": "লিডারবোর্ডের updatedTime এই ইভেন্টের সময়কালের অনেক বাইরে ({detail}) — সম্ভবত অন্য ইভেন্টের আইডি",
        "evid_warn_duplicate_other_event": "এই আইডি ইতিমধ্যেই অন্য একটি ইভেন্টে ব্যবহৃত হয়েছে ({detail})",
        "evid_warn_sprint_pattern_proximity": "সতর্কতা (আনুমানিক): এই আইডিটি আরেকটি Main ID-র খুব কাছাকাছি ({detail}) — এটি Sprint Round-এর আইডি হতে পারে, Main Reward Pool নয়",
        "evid_warn_sprint_scale_heuristic": "সতর্কতা (আনুমানিক): ডেটা/রিওয়ার্ড ধরন Sprint Round (শুধু Top 5)-এর মতো দেখাচ্ছে, Main Reward Pool নয়",
        "evid_warn_low_ranked_for_age": "সতর্কতা (আনুমানিক): ইভেন্টের সময়ের তুলনায় র‍্যাংকড সংখ্যা অস্বাভাবিক কম ({detail}) — Sprint বা অন্য ইভেন্ট হতে পারে",
        "evid_warn_top_vol_below_min": "ক্রস-চেক সতর্কতা: Top 1 ভলিউম এই ইভেন্টের সর্বনিম্ন ভলিউমের চেয়ে কম ({detail})",
        "evid_warn_volumes_not_descending": "ক্রস-চেক সতর্কতা: র‍্যাংক অনুযায়ী ভলিউম বড় থেকে ছোট ক্রমে নেই ({detail})",
        "evid_warning_screen": (
            "❌ <b>এই ইভেন্ট আইডিটি ভুল মনে হচ্ছে / গুরুতর সতর্কতা আছে:</b>\n"
            "{warnings_block}\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>প্রদত্ত আইডি:</b> <code>{rid}</code>\n"
            "{probe_summary}\n\n"
            "<i>কিছু সেভ করা হয়নি। অনুগ্রহ করে যাচাই করে অন্য আইডি চেষ্টা করুন (নিশ্চিত হলে কেবল \"অযাচাইকৃত হিসেবে সেভ করুন\" চাপুন)।</i>"
        ),
        "evid_blocked_screen": (
            "⚠️ <b>যাচাইকরণ সম্পূর্ণ করা যায়নি</b> (এটি \"ভুল আইডি\" নয়)\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>প্রদত্ত আইডি:</b> <code>{rid}</code>\n"
            "<b>কারণ:</b> বাইন্যান্স প্রোব রেট-লিমিট, ব্লক বা নেটওয়ার্ক সমস্যায় পড়েছে (<code>{detail}</code>)। বিস্তারিত এরর লগে সংরক্ষিত।\n\n"
            "একটু পরে আবার যাচাই করুন অথবা আপাতত <b>অযাচাইকৃত</b> হিসেবে সেভ করুন।"
        ),
        "evid_confirm_screen": (
            "✅ <b>লাইভ যাচাই সফল — অনুগ্রহ করে ইভেন্টটি মিলিয়ে নিশ্চিত করুন</b>\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>প্রদত্ত আইডি:</b> <code>{rid}</code>\n"
            "{probe_summary}\n\n"
            "ℹ️ <i>সতর্কতা: অন্য কোনো টুর্নামেন্টের বৈধ বাইন্যান্স আইডিও প্রযুক্তিগত যাচাইয়ে পাস করতে পারে। "
            "সেভ করার আগে উপরের র‍্যাংকড সংখ্যা, Top 1 ভলিউম এবং আপডেট সময় এই ইভেন্টের সাথে মেলে কিনা নিশ্চিত করুন।</i>"
        ),
        "evid_probe_summary_block": (
            "• র‍্যাংকড অংশগ্রহণকারী: <b>{ranked}</b>\n"
            "• Top 1 ভলিউম: <b>{top_vol}</b>\n"
            "• লিডারবোর্ড আপডেট: <b>{updated}</b>"
        ),
        "evid_saved_verified_summary": (
            "✅ <b>ইভেন্ট আইডি সেভ ও লক হয়েছে 🔒</b>\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>ইভেন্ট আইডি:</b> <code>{rid}</code> (যাচাইকৃত)\n"
            "{lb_summary}\n"
            "{next_note}"
        ),
        "evid_saved_unverified_summary": (
            "⚠️ <b>ইভেন্ট আইডি অযাচাইকৃত হিসেবে সেভ ও লক হয়েছে 🔒</b>\n\n"
            "<b>ইভেন্ট:</b> {title}\n"
            "<b>ইভেন্ট আইডি:</b> <code>{rid}</code> (<b>অযাচাইকৃত</b>)\n"
            "<i>অ্যাডমিন ওভাররাইডে সেভ হয়েছে। যেকোনো সময় 🔄 লিডারবোর্ড আপডেট বা পুনরায় যাচাই করতে পারবেন।</i>\n"
            "{next_note}"
        ),
        "evid_all_remaining_done": "\n🎉 সব চলমান/আসন্ন স্পট টুর্নামেন্টে এখন ইভেন্ট আইডি সেট করা হয়েছে!",
        "evid_remaining_prompt": "\n📌 আরও <b>{remaining_bn}টি</b> স্পট টুর্নামেন্টে ইভেন্ট আইডি বাকি আছে। চালিয়ে যেতে নিচে <b>পরবর্তী</b> ট্যাপ করুন।",
        "evid_stale_notice": "⚠️ এই ইভেন্ট আইডি স্ক্রিনটি পুরানো বা অন্য ইভেন্টের ছিল। কিছু সেভ করা হয়নি।",
        "generic_user_error": "দুঃখিত, আপনার অনুরোধ প্রসেস করতে সাময়িক সমস্যা হয়েছে। একটু পরে আবার চেষ্টা করুন।",
        "cold_loading": "⏳ লাইভ টোকেন ডেটা প্রস্তুত হচ্ছে, একটু অপেক্ষা করুন...",
        "err_logs_header": (
            "🧾 <b>এরর লগ</b> (ফিল্টার: <b>{filter}</b>)\n\n"
            "<b>গত ২৪ ঘণ্টা:</b> 🚨 Critical: <b>{crit}</b> | ❌ Error: <b>{err}</b> | "
            "⚠️ Warning: <b>{warn}</b> | ℹ️ Info: <b>{info}</b>\n"
            "<b>সর্বশেষ Critical:</b> {last_crit}\n"
            "{checkers_block}\n"
            "মোট এন্ট্রি: <b>{total}</b>"
        ),
        "err_logs_empty": "এই ফিল্টারে কোনো এরর লগ নেই।",
        "err_logs_not_found": "এরর লগ এন্ট্রি পাওয়া যায়নি।",
        "btn_err_download_txt": "📄 এরর লগ ডাউনলোড (.txt)",
        "btn_err_download_last50": "📄 শেষ ৫০টি লগ (.txt)",
        "btn_err_explain_bn": "🤖 সর্বশেষ এরর ব্যাখ্যা (বাংলা)",
        "btn_err_copy_muse": "📋 Copy for Muse",
        "btn_err_copy_last10": "📋 শেষ ১০টি এরর কপি",
        "btn_err_clear": "🗑 লগ ক্লিয়ার করুন",
        "btn_err_yes_clear": "✅ হ্যাঁ",
        "err_download_caption": "📄 এরর লগ রিপোর্ট ({count}টি এরর, নতুনগুলো উপরে, সিক্রেট লুকানো)। রিভিউয়ের জন্য ফাইলটি Muse-কে পাঠাতে পারেন।",
        "err_download_rate_limited": "⏳ আবার এরর লগ ডাউনলোড করার আগে {seconds} সেকেন্ড অপেক্ষা করুন।",
        "err_download_empty": "ডাউনলোড করার মতো কোনো এরর লগ এখনো নেই।",
        "err_clear_confirm": "ডাটাবেস থেকে সব এরর লগ মুছে ফেলবেন? এটি আর ফেরানো যাবে না।",
        "err_cleared_ok": "🗑 মোট <b>{count}</b> টি এরর লগ মুছে ফেলা হয়েছে।",
        "gemini_err_not_configured": "⚠️ Gemini AI কনফিগার করা নেই (Render Environment-এ GEMINI_API_KEY সেট করুন)। AI ছাড়াই বট চলবে।",
        "gemini_err_auth_invalid": "⚠️ Gemini API কী অবৈধ বা অনুমতি নেই (HTTP {status})। Render Environment-এ GEMINI_API_KEY যাচাই করুন। বিস্তারিত এরর লগে আছে।",
        "gemini_err_model_not_found": "⚠️ Gemini মডেল '{model}' পাওয়া যায়নি বা আপনার API কী/টিয়ারে সমর্থিত নয় (HTTP {status})। Render Environment-এ GEMINI_MODEL যাচাই করুন। বিস্তারিত এরর লগে আছে।",
        "gemini_err_quota": "⚠️ Gemini কোটা শেষ বা রেট লিমিট হয়েছে (HTTP {status})। কিছুক্ষণ পর আবার চেষ্টা করুন। বিস্তারিত এরর লগে আছে।",
        "gemini_err_timeout_network": "⚠️ Gemini অনুরোধে টাইমআউট বা নেটওয়ার্ক ত্রুটি হয়েছে। একটু পরে আবার চেষ্টা করুন। বিস্তারিত এরর লগে আছে।",
        "gemini_err_schema": "⚠️ Gemini-র উত্তর JSON/স্কিমা যাচাইয়ে ব্যর্থ হয়েছে। বিস্তারিত এরর লগে আছে।",
        "gemini_err_numbers_unverified": "⚠️ অফিসিয়াল তথ্যের সংখ্যার সাথে না মেলায় Gemini ড্রাফট বাতিল করা হয়েছে। বিস্তারিত এরর লগে আছে।",
        "gemini_err_http": "⚠️ Gemini অনুরোধ ব্যর্থ হয়েছে (HTTP {status}, মডেল '{model}')। বিস্তারিত এরর লগে আছে।",
        "gemini_err_unknown": "⚠️ Gemini অনুরোধ ব্যর্থ হয়েছে (বিস্তারিত এরর লগে দেখুন)। AI ছাড়াই বট চলবে।",
        "rate_limited_toast": "অনুগ্রহ করে একটু অপেক্ষা করে আবার চাপুন।",
        "invalid_callback_toast": "এই বাটনটি পুরানো বা অবৈধ।",
        "btn_prev_page": "◀️ আগের",
        "btn_next_page": "পরের ▶️",
        "scan_progress_start": "🔍 <b>সম্পূর্ণ স্ক্যান শুরু হয়েছে</b>\nস্পট, ওয়েব৩ (DeFi + বুস্টার + Pre-TGE) এবং আলফা সূত্র চেক করা হচ্ছে…",
        "scan_progress_sources_header": "🔍 <b>সম্পূর্ণ স্ক্যান চলছে</b>",
        "scan_progress_found_so_far": "এখন পর্যন্ত পাওয়া গেছে: <b>{found}</b>",
        "scan_progress_validating": "🔍 <b>সম্পূর্ণ স্ক্যান চলছে</b>\nইভেন্টগুলো যাচাই ও ডুপ্লিকেট চেক করা হচ্ছে…",
        "scan_progress_live": "🔍 <b>সম্পূর্ণ স্ক্যান চলছে</b>\nস্পট লিডারবোর্ড ও অন-চেইন DeFi ডেটা আপডেট করা হচ্ছে…",
        "scan_already_running": "⏳ একটি সম্পূর্ণ স্ক্যান ইতিমধ্যেই চলছে। শেষ হওয়া পর্যন্ত অপেক্ষা করুন।",
        "scan_cooldown": "⏳ আরেকটি সম্পূর্ণ স্ক্যান চালানোর আগে {seconds} সেকেন্ড অপেক্ষা করুন।",
        "scan_summary_header": (
            "✅ <b>ওনার ফুল স্ক্যান সম্পন্ন</b> ({duration})\n\n"
            "• পাওয়া গেছে: <b>{found}</b>\n"
            "• ইতিমধ্যেই আছে / স্কিপড: <b>{skipped}</b>\n"
            "• নতুন যোগ হয়েছে: <b>{added}</b>\n"
            "• ব্যর্থ / অবৈধ: <b>{invalid}</b>"
        ),
        "scan_summary_partial_header": (
            "⚠️ <b>ওনার ফুল স্ক্যান সম্পন্ন (আংশিক)</b> ({duration})\n\n"
            "• পাওয়া গেছে: <b>{found}</b>\n"
            "• ইতিমধ্যেই আছে / স্কিপড: <b>{skipped}</b>\n"
            "• নতুন যোগ হয়েছে: <b>{added}</b>\n"
            "• ব্যর্থ / অবৈধ: <b>{invalid}</b>"
        ),
        "scan_summary_all_failed_header": (
            "❌ <b>ওনার ফুল স্ক্যান ব্যর্থ — সব সূত্র ব্যর্থ হয়েছে</b> ({duration})\n\n"
            "⚠️ সবগুলো সূত্র ব্যর্থ হওয়ায় লাইভ ইভেন্ট যাচাই করা যায়নি। "
            "আগের কোনো ইভেন্ট বদলানো বা মুছে ফেলা হয়নি — পরে আবার চেষ্টা করুন।"
        ),
        "scan_total_cap_note": "⏱️ স্ক্যানের সর্বোচ্চ সময়সীমা পূর্ণ হয়েছে; এর আগ পর্যন্ত পাওয়া ফলাফল সংরক্ষণ করা হয়েছে।",
        "scan_section_per_source": "সূত্রভিত্তিক ফলাফল",
        "scan_section_per_type": "ইভেন্ট ধরন অনুযায়ী",
        "scan_section_added": "নতুন যোগ হওয়া ইভেন্ট",
        "scan_section_defi": "DeFi ইভেন্ট স্ক্যান",
        "scan_section_invalid": "অবৈধ / রিভিউ প্রয়োজন",
        "scan_section_source_errors": "ব্যর্থ সূত্রসমূহ",
        "scan_source_error_note": "আগের কোনো ইভেন্ট মুছে ফেলা হয়নি। ব্যর্থ সূত্রগুলো উপরে জানানো হয়েছে।",
        "btn_cancel_scan": "❌ স্ক্যান বাতিল করুন",
        "scan_progress_cancel_hint": "\n<i>ব্যাকগ্রাউন্ডে চলছে — চাইলে স্ক্যান বাতিল বা অন্য মেনুতে যেতে পারেন।</i>",
        "scan_cancelling": "🛑 <b>ফুল স্ক্যান বাতিল করা হচ্ছে…</b>\nনিরাপদ ধাপে থামিয়ে আংশিক ফলাফল শীঘ্রই পাঠানো হবে।",
        "scan_nothing_to_cancel": "ℹ️ এই মুহূর্তে কোনো ফুল স্ক্যান চলছে না।",
        "scan_summary_cancelled_header": (
            "🛑 <b>ওনার ফুল স্ক্যান বাতিল হয়েছে</b> ({duration})\n\n"
            "• পাওয়া গেছে (যাচাইকৃত): <b>{found}</b>\n"
            "• ইতিমধ্যেই আছে / স্কিপড: <b>{skipped}</b>\n"
            "• নতুন যোগ হয়েছে: <b>{added}</b>\n"
            "• ব্যর্থ / অবৈধ: <b>{invalid}</b>"
        ),
        "admin_events_filter": "📋 <b>ইভেন্ট পরিচালনা</b>\nস্ট্যাটাস অনুযায়ী ফিল্টার করুন:",
        "btn_filter_running": "🟢 চলমান",
        "btn_filter_upcoming": "🟡 আসন্ন",
        "btn_filter_hidden": "👁️ লুকানো",
        "btn_filter_ended": "⚪ শেষ",
        "btn_filter_deleted": "🗑️ ডিলিটেড",
        "btn_open_premium_webapp": "⚡ BME প্রিমিয়াম পোর্টাল খুলুন",
        "btn_view_premium_benefits": "প্রিমিয়াম সুবিধা দেখুন",
        "btn_profile": "প্রোফাইল",
        "btn_renew_premium": "🔄 প্রিমিয়াম রিনিউ করুন",
        "nonpremium_home_title": (
            "👑 <b>Binance Master Event (BME) — প্রিমিয়াম</b>\n\n"
            "লাইভ বাইন্যান্স ইভেন্ট, রিওয়ার্ড ক্যালকুলেটর, লিডারবোর্ড ও তাৎক্ষণিক অ্যালার্ট পেতে "
            "একটি সক্রিয় BME প্রিমিয়াম সাবস্ক্রিপশন প্রয়োজন।\n\n"
            "নিচের বাটন থেকে প্রিমিয়াম সুবিধা দেখুন অথবা আপনার প্রোফাইল চেক করুন:"
        ),
        "profile_renew_prompt": "⏳ আপনার সাবস্ক্রিপশনের মেয়াদ শীঘ্রই শেষ হবে। আগেই রিনিউ করলে বাকি দিন যোগ হবে:",
        "profile_subscribe_prompt": "⚡ USDT (BSC) দিয়ে BME প্রিমিয়াম চালু করতে বা ৩,০০০+ চ্যানেল অ্যাডমিন আবেদন করতে নিচে ট্যাপ করুন:",
        "premium_pitch_message": (
            "👑 <b>Binance Master Event (BME) — প্রিমিয়াম অ্যাক্সেস</b>\n\n"
            "বাইন্যান্সের প্রতিটি ভেরিফায়েড ইভেন্টে সবার আগে এগিয়ে থাকুন:\n"
            "• 🏦 <b>বাইন্যান্স ইন্টারনাল</b> — স্পট ট্রেডিং টুর্নামেন্ট, লাইভ Top 1,000-এর পরের হিসাব ও প্রতি 1,000 ভলিউমে আনুমানিক USDT রিওয়ার্ড\n"
            "• 🌐 <b>বাইন্যান্স ওয়েব৩</b> — DeFi সমান ভাগের প্রায়োরিটি অ্যালার্ট, বুস্টার লাইভ স্লট ও Pre-TGE Commit/বরাদ্দ অ্যালার্ট\n"
            "• ⚡ <b>বাইন্যান্স আলফা</b> — আলফা পয়েন্টস ক্লেইম, থ্রেশহোল্ড ড্রপ ও আলফা ট্রেডিং সম্পূর্ণ মাল্টিপ্লায়ার সূচি\n"
            "• 🧮 <b>স্মার্ট ক্যালকুলেটর</b> — স্পট রিওয়ার্ড ও আলফা ইফেক্টিভ ভলিউম ক্যালকুলেটর\n"
            "• 🔔 <b>তাৎক্ষণিক পুশ নোটিফিকেশন</b> — ঢাকা সময়ের কাউন্টডাউনসহ রিয়েল-টাইম অ্যালার্ট\n\n"
            "নিচের বাটনে ট্যাপ করে ১ মাস থেকে ১ বছরের প্ল্যান বেছে নিন, USDT (BSC) দিয়ে সাথে সাথে অ্যাক্টিভ করুন, অথবা ৩,০০০+ চ্যানেল অ্যাডমিন হলে ফ্রি আনলিমিটেডের জন্য আবেদন করুন:"
        ),
        "premium_gate_denied": (
            "🔒 <b>প্রিমিয়াম ফিচার লক করা আছে</b>\n\n"
            "এই ফিচারটি ব্যবহার করতে একটি সক্রিয় <b>Binance Master Event (BME)</b> প্রিমিয়াম সাবস্ক্রিপশন প্রয়োজন।\n"
            "নিচের বাটনে ট্যাপ করে USDT (BSC) দিয়ে সাথে সাথে চালু করুন বা ৩,০০০+ চ্যানেল অ্যাডমিন আবেদন করুন:"
        ),
        "btn_filter_review": "⚠️ রিভিউ প্রয়োজন",
        "admin_event_actions": (
            "🛠️ <b>অ্যাডমিন ইভেন্ট নিয়ন্ত্রণ</b>\n\n"
            "<b>{title}</b>\n"
            "ধরন: <code>{event_type}</code> | স্ট্যাটাস: <b>{status}</b>\n"
            "লুকানো: <b>{is_hidden}</b> | রিভিউ: <b>{needs_review}</b>\n"
            "লক করা ফিল্ড: {locked}"
        ),
        "btn_admin_edit": "✏️ বিস্তারিত এডিট",
        "btn_admin_hide": "👁️ লুকান",
        "btn_admin_unhide": "👁️ দেখান",
        "btn_admin_delete": "🗑️ ডিলিট",
        "btn_admin_restore": "♻️ পুনরুদ্ধার",
        "btn_admin_refresh_now": "🔄 এখনই রিফ্রেশ",
        "btn_admin_update_leaderboard": "🔄 লিডারবোর্ড আপডেট",
        "lb_update_progress": "🔄 <b>বাইন্যান্স থেকে লিডারবোর্ড আপডেট হচ্ছে…</b>\nপ্যাজিনেটেড র‍্যাংক ডেটা আনা হচ্ছে।",
        "lb_update_summary_updated": "✅ <b>লিডারবোর্ড আপডেট হয়েছে</b> (ব্যবহারকারীদের জানানো হয়েছে)",
        "lb_update_summary_unchanged": "ℹ️ <b>লিডারবোর্ড অপরিবর্তিত</b> (DB রি-রাইট বা নোটিফিকেশন হয়নি)",
        "lb_update_cooldown": "⏳ আবার এই লিডারবোর্ড আপডেট করার আগে {seconds} সেকেন্ড অপেক্ষা করুন।",
        "lb_update_blocked_202": (
            "⚠️ বাইন্যান্স ল্যান্ডিং পেজ HTTP 202 চ্যালেঞ্জ দেখিয়েছে (বাইপাস করা হয়নি)। "
            "Edit Details-এ <b>Leaderboard Resource ID</b> দিন অথবা <b>Top 1,000-পরবর্তী ডেটা সেট</b> ব্যবহার করুন।"
        ),
        "lb_update_failed": "⚠️ লিডারবোর্ড আপডেট ব্যর্থ — আগের সঠিক ডেটা রাখা হয়েছে (এরর লগে সংরক্ষিত)।",
        "btn_admin_ai_bn_draft": "🤖 AI বাংলা ড্রাফট",
        "btn_admin_retranslate_bn": "🌐 বাংলা পুনরায় অনুবাদ",
        "btn_admin_join_guide": "📘 জয়েন গাইড (BN/EN)",
        "btn_admin_preview_card": "👁️ ইউজার কার্ড প্রিভিউ",
        "btn_admin_edit_guide_bn": "✏️ বাংলা গাইড এডিট",
        "btn_admin_edit_guide_en": "✏️ ইংরেজি গাইড এডিট",
        "btn_admin_regen_guide": "🔄 গাইড রিজেনারেট",
        "btn_admin_set_after_1000": "📊 Top 1,000-পরবর্তী ডেটা সেট",
        "btn_admin_approve_publish": "✅ অনুমোদন ও পাবলিশ",
        "admin_after_1000_prompt": (
            "📊 <b>Top 1,000-পরবর্তী ডেটা সেট (ম্যানুয়াল ফলব্যাক)</b>\n\n"
            "পাঠান: <code>after_1000_count | total_volume_usd</code>\n"
            "ঐচ্ছিক ৩য় মান: <code>after_1000_count | total_volume_usd | ranked_total</code>\n"
            "উদাহরণ: <code>545 | 286246.85</code> অথবা <code>545 | 286246.85 | 1545</code>\n\n"
            "বট নিজেই Decimal হিসাব করে প্রতি 1,000 ভলিউমে রিওয়ার্ড বের করবে এবং অ্যাডমিন প্রদত্ত হিসেবে সময়সহ সংরক্ষণ করবে।\n"
            "বাতিল করতে /cancel পাঠান।"
        ),
        "admin_after_1000_bad_input": (
            "❌ অবৈধ ফরম্যাট। ধনাত্মক সংখ্যা দিয়ে <code>count | total_volume</code> লিখুন "
            "(যেমন <code>545 | 286246.85</code>)। শূন্য বা ঋণাত্মক মান গ্রহণযোগ্য নয়।"
        ),
        "admin_after_1000_saved": (
            "✅ অ্যাডমিন প্রদত্ত Top 1,000-পরবর্তী ডেটা সংরক্ষিত: <b>{count}</b> জন ব্যবহারকারী, "
            "ভলিউম <b>{volume}</b>{per_1000_part}।"
        ),
        "admin_confirm_delete": "এই ইভেন্টটি ডিলিট করবেন? ব্যবহারকারীরা আর দেখতে পাবে না।",
        "admin_deleted_ok": "🗑️ ইভেন্ট ডিলিট করা হয়েছে (অডিটের জন্য DB-তে সংরক্ষিত)।",
        "admin_restored_ok": "♻️ ইভেন্ট পুনরুদ্ধার করা হয়েছে।",
        "admin_hidden_ok": "👁️ ইভেন্ট ব্যবহারকারীদের কাছ থেকে লুকানো হয়েছে।",
        "admin_unhidden_ok": "👁️ ইভেন্ট আবার ব্যবহারকারীদের জন্য দৃশ্যমান।",
        "admin_approved_ok": "✅ ইভেন্ট অনুমোদন ও পাবলিশ করা হয়েছে!",
        "admin_stats_text": (
            "📊 <b>বট পরিসংখ্যান</b>\n\n"
            "👥 মোট ব্যবহারকারী: <b>{total_users}</b>\n"
            "🔔 নোটিফিকেশন চালু: <b>{notif_on_users}</b>\n"
            "🚫 ব্লকড ব্যবহারকারী: <b>{blocked_users}</b>\n"
            "🟢 চলমান ইভেন্ট: <b>{running_events}</b>\n"
            "⚠️ রিভিউ প্রয়োজন: <b>{review_events}</b>\n"
            "⏱️ সর্বশেষ চেক: <b>{last_check}</b>"
        ),
        # Manage Admins
        "admin_manage_title": "👥 <b>অ্যাডমিন পরিচালনা</b>\nবর্তমান অ্যাডমিনরা:",
        "btn_add_admin": "➕ অ্যাডমিন যোগ করুন",
        "btn_remove_admin": "❌ সরান {label}",
        "admin_ask_target": (
            "নতুন অ্যাডমিনের ইউজারনেম (<code>@username</code>) অথবা নিউমেরিক টেলিগ্রাম "
            "User ID পাঠান।\nবাতিল করতে /cancel পাঠান।"
        ),
        "admin_username_not_started": (
            "এই ব্যবহারকারী এখনো বটটি স্টার্ট করেননি। প্রথমে তাকে /start চাপতে বলুন, "
            "অথবা তার নিউমেরিক User ID পাঠান।"
        ),
        "admin_invalid_target": "অবৈধ ইনপুট। @username অথবা নিউমেরিক Telegram User ID পাঠান।",
        "admin_confirm_appoint": (
            "এই ব্যবহারকারীকে অ্যাডমিন হিসেবে নিয়োগ দেবেন?\n"
            "User ID: <code>{user_id}</code>\n"
            "Username: {username}"
        ),
        "admin_appointed_ok": "✅ ব্যবহারকারী <code>{user_id}</code> এখন অ্যাডমিন।",
        "admin_appointed_notice": "আপনি এখন এই বটের অ্যাডমিন। (You are now an admin of this bot.)",
        "admin_removed_ok": "✅ অ্যাডমিন <code>{user_id}</code> সরানো হয়েছে।",
        "admin_cannot_remove_owner": "ওনারকে সরানো যাবে না।",
        # Edit Details
        "admin_edit_pick_field": (
            "✏️ <b>ইভেন্ট এডিট</b>\n"
            "🔒 চিহ্নিত ফিল্ডগুলো অটো-চেকার পরিবর্তন করবে না।\n"
            "এডিট করার জন্য একটি ফিল্ড বেছে নিন:"
        ),
        "admin_edit_pick_lang": "<b>{field}</b> এডিট করার ভাষা বেছে নিন:",
        "admin_edit_send_value": (
            "<b>{field}</b> ({lang_label})-এর নতুন মান পাঠান।\n"
            "{hint}\n"
            "বাতিল করতে /cancel পাঠান।"
        ),
        "admin_edit_saved": "✅ সংরক্ষিত এবং লক করা হয়েছে: <b>{field}</b> ({lang_label}) 🔒।",
        "admin_rank_sum_error": (
            "❌ প্রত্যাখ্যাত: র‍্যাংক টেবিলের যোগফল <b>{actual}</b>, যা ঘোষিত প্রাইজ পুল "
            "<b>{expected}</b>-এর সাথে মিলছে না। ঠিক করে আবার পাঠান।"
        ),
        # Manual Add Wizard
        "wiz_cancelled": "❌ বাতিল করা হয়েছে।",
        "wiz_step_1": "➕ <b>ইভেন্ট যোগ করুন (ধাপ ১/১৩)</b>\nক্যাটাগরি বেছে নিন:",
        "wiz_step_2": "➕ <b>ইভেন্ট যোগ করুন (ধাপ ২/১৩)</b>\nসাব-ক্যাটাগরি বেছে নিন:",
        "wiz_step_3": "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৩/১৩)</b>\nইভেন্টের ধরন বেছে নিন:",
        "wiz_step_4": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৪/১৩)</b>\n"
            "<b>বাংলায় শিরোনাম</b> লিখুন:\n"
            "উদাহরণ: <code>স্পট ট্রেডিং টুর্নামেন্ট সিজন ১৬</code>"
        ),
        "wiz_step_5": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৫/১৩)</b>\n"
            "<b>ইংরেজিতে শিরোনাম</b> লিখুন:\n"
            "উদাহরণ: <code>Spot Trading Tournament Season 16</code>"
        ),
        "wiz_step_6": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৬/১৩)</b>\n"
            "<b>শুরুর তারিখ ও সময় (UTC)</b> লিখুন:\n"
            "ফরম্যাট: <code>YYYY-MM-DD HH:MM UTC</code>\n"
            "উদাহরণ: <code>2026-12-10 10:00 UTC</code>"
        ),
        "wiz_step_7": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৭/১৩)</b>\n"
            "<b>শেষের তারিখ ও সময় (UTC)</b> লিখুন (শুরুর পরের হতে হবে):\n"
            "ফরম্যাট: <code>YYYY-MM-DD HH:MM UTC</code>\n"
            "উদাহরণ: <code>2026-12-17 10:00 UTC</code>"
        ),
        "wiz_step_8": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৮/১৩)</b>\n"
            "<b>প্রাইজ পুল</b> লিখুন (পরিমাণ + টোকেন সিম্বল):\n"
            "উদাহরণ: <code>400 BNB</code> বা <code>1,000,000 STRN</code>"
        ),
        "wiz_step_9_spot": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৯/১৩ — স্পট তথ্য)</b>\n"
            "প্রতি লাইনে তথ্য পাঠান:\n"
            "<code>pairs: ETH/USDC, SIGN/USDT\n"
            "min_volume: 500 USD\n"
            "ranks:\n"
            "1st | 4 BNB\n"
            "2nd | 3.2 BNB\n"
            "3rd-1000th | 392.8 BNB</code>\n"
            "<i>র‍্যাংক রিওয়ার্ডের যোগফল অবশ্যই প্রাইজ পুলের সমান হতে হবে।</i>"
        ),
        "wiz_step_9_alpha_trading": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৯/১৩ — আলফা ট্রেডিং তথ্য)</b>\n"
            "প্রতি লাইনে তথ্য পাঠান:\n"
            "<code>token: STRN\n"
            "rounds: 2\n"
            "pool_per_round: 1,000,000 STRN\n"
            "per_winner: 500 STRN\n"
            "winners_count: 2000\n"
            "early_bird: Day 1-2: 2.0x, Day 3-4: 1.8x, Day 5: 1.5x, Day 6: 1.3x, Day 7: 1.0x</code>"
        ),
        "wiz_step_9_alpha_points": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৯/১৩ — আলফা পয়েন্টস তথ্য)</b>\n"
            "প্রতি লাইনে তথ্য পাঠান:\n"
            "<code>token: CYS\n"
            "event_kind: Airdrop\n"
            "threshold: 245\n"
            "cost_points: 15\n"
            "allocation: 60 CYS\n"
            "drop_rule: -5 points every 5 minutes</code>"
        ),
        "wiz_step_9_defi": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৯/১৩ — DeFi তথ্য)</b>\n"
            "প্রতি লাইনে তথ্য পাঠান:\n"
            "<code>vault_name: Plume nFXCF\n"
            "protocol: Plume / Nest\n"
            "deposit_token: USDC\n"
            "min_deposit: 100 USDC\n"
            "apy: ~10% APY\n"
            "lock_period: 60 days\n"
            "redemption: Monthly; 45-90 days (instant 0.15% fee)</code>"
        ),
        "wiz_step_9_booster": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ৯/১৩ — বুস্টার তথ্য)</b>\n"
            "আগে প্রজেক্টের তথ্য পাঠান:\n"
            "<code>project: Project Name\n"
            "token: TKN\n"
            "threshold: 61 Alpha Points (checked, not spent)\n"
            "vesting: Locked until project unlock</code>\n"
            "এরপর প্রতিটি কোয়েস্ট আলাদা মেসেজে পাঠান এবং শেষ হলে /done পাঠান।"
        ),
        "wiz_step_9_booster_quests": (
            "একটি কোয়েস্ট পাঠান (যেমন: <code>Swap $50 on BNB Chain — verified on-chain</code>), "
            "অথবা শেষ হলে /done পাঠান (কমপক্ষে ১টি কোয়েস্ট আবশ্যক)।"
        ),
        "wiz_step_10": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ১০/১৩)</b>\n"
            "<b>বাংলায় কীভাবে অংশ নেবেন</b> লিখুন (ধাপ আকারে):\n"
            "উদাহরণ:\n<code>১. ইভেন্ট পেজে [Join Now] ক্লিক করুন\n২. যোগ্য পেয়ারে ট্রেড করুন</code>"
        ),
        "wiz_step_11": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ১১/১৩)</b>\n"
            "<b>ইংরেজিতে কীভাবে অংশ নেবেন</b> লিখুন:\n"
            "উদাহরণ:\n<code>1. Click [Join Now] on the event page\n2. Trade eligible pairs</code>"
        ),
        "wiz_step_12": (
            "➕ <b>ইভেন্ট যোগ করুন (ধাপ ১২/১৩)</b>\n"
            "<b>অফিসিয়াল বাইন্যান্স লিংক</b> দিন:\n"
            "অবশ্যই <code>https://www.binance.com/</code> অথবা <code>https://web3.binance.com/</code> দিয়ে শুরু হতে হবে।"
        ),
        "wiz_step_13_preview": (
            "➕ <b>প্রিভিউ (ধাপ ১৩/১৩ — {lang_label})</b>\n"
            "পাবলিশ করার আগে সবকিছু যাচাই করুন:\n\n{preview}"
        ),
        "wiz_btn_preview_en": "🇬🇧 ইংরেজি প্রিভিউ",
        "wiz_btn_preview_bn": "🇧🇩 বাংলা প্রিভিউ",
        "wiz_bad_date": "তারিখের ফরম্যাট সঠিক নয়। <code>YYYY-MM-DD HH:MM UTC</code> ব্যবহার করুন (যেমন <code>2026-12-10 10:00 UTC</code>)।",
        "wiz_end_before_start": "শেষের সময় অবশ্যই শুরুর সময়ের পরে হতে হবে। আবার চেষ্টা করুন।",
        "wiz_ended_warn": (
            "⚠️ <b>সতর্কতা: এই ইভেন্টটি ইতিমধ্যেই শেষ হয়ে গেছে!</b>\n"
            "শেষ সময়: <code>{end_time}</code>\n\n"
            "ডিফল্ট অ্যাকশন হলো <b>বাতিল</b>। আপনি যদি নিশ্চিতভাবে যোগ করেন, তবে এটি <b>শেষ হয়েছে</b> "
            "হিসেবে থাকবে (শেষের ২০ দিন পর স্বয়ংক্রিয়ভাবে মুছে টুম্বস্টোন হবে; কোনো নতুন-ইভেন্ট নোটিফিকেশন যাবে না)।"
        ),
        "btn_wiz_ended_cancel": "❌ বাতিল (ডিফল্ট)",
        "btn_wiz_ended_confirm": "⚠️ হ্যাঁ, শেষ হওয়া ইভেন্ট যোগ করুন",
        "wiz_bad_pool": "পরিমাণ এবং টোকেন সিম্বল উভয়ই লিখুন (যেমন <code>400 BNB</code>)।",
        "wiz_bad_url": "অবৈধ লিংক। অবশ্যই <code>https://www.binance.com/</code> বা <code>https://web3.binance.com/</code> দিয়ে শুরু হতে হবে।",
        "wiz_need_quest": "/done পাঠানোর আগে কমপক্ষে ১টি কোয়েস্ট যোগ করুন।",
        "wiz_published": "✅ ম্যানুয়াল ইভেন্ট পাবলিশ হয়েছে এবং ব্যবহারকারীদের জানানো হয়েছে!",
        "wiz_validation_failed": "❌ যাচাই ব্যর্থ হয়েছে:\n{errors}",
        # Tools / Alerts / Details exact Section 17 button labels & UI strings (v2.1.0)
        "home_tools": "টুলস",
        "home_alerts": "অ্যালার্ট",
        "home_details": "ডিটেইলস",
        "tools_price": "💲 দাম",
        "tools_chart": "📈 চার্ট",
        "tools_hourly": "🕐 ঘণ্টার Volume",
        "tools_search": "🔍 খুঁজুন",
        "tools_info": "ℹ️ তথ্য",
        "tools_top": "🚀 Top/Losers",
        "alerts_price": "🔔 Price Alert",
        "alerts_whale": "🐋 Whale Alert",
        "alerts_spike": "⚡ Spike Alert",
        "alerts_mine": "📋 আমার Alert",
        "details_airdrops": "🪂 Airdrop",
        "details_upcoming": "📅 আসন্ন",
        "details_project": "🧩 Project",
        "details_backers": "🏦 Backers",
        "details_unlocks": "🔓 Unlock",
        "common_back": "⬅️ পেছনে",
        "common_home": "🏠 হোম",
        "common_cancel": "✖️ বাতিল",
        "common_refresh": "🔄 আবার দেখুন",
        "common_next": "➡️ পরের",
        "common_prev": "⬅️ আগের",
        "pick_type_token": "⌨️ token-এর নাম লিখুন",
        "alert_new": "➕ নতুন Alert",
        "alert_on": "✅ চালু",
        "alert_off": "⏸️ বন্ধ",
        "alert_edit": "✏️ বদলান",
        "alert_delete": "🗑️ মুছুন",
        "price_above": "⬆️ উপরে গেলে",
        "price_below": "⬇️ নিচে নামলে",
        "whale_buy": "🟢 শুধু কেনা",
        "whale_sell": "🔴 শুধু বেচা",
        "whale_both": "🔁 কেনা ও বেচা দুটোই",
        "spike_up": "⬆️ শুধু বাড়লে",
        "spike_down": "⬇️ শুধু কমলে",
        "spike_both": "🔁 দুই দিকেই",
        "set_price_alert": "🔔 Price Alert সেট করুন",
        "unlock_remind": "⏰ মনে করিয়ে দাও",
        "btn_save": "✅ সেভ করুন",
        "btn_search_again": "🔍 আবার খুঁজুন",
        "btn_search_wider": "🌐 আরো খুঁজুন (CoinGecko)",
        "btn_alert_repeat_once": "1️⃣ একবার",
        "btn_alert_repeat_yes": "🔁 বারবার",
        "btn_edit_amount": "✏️ পরিমাণ বদলান",
        "btn_edit_side": "✏️ দিক বদলান",
        "btn_edit_tokens": "✏️ Token বদলান",
        "btn_add_token": "➕ Token যোগ করুন",
        "listing_alpha_listed": "🟡 Binance Alpha-তে listed",
        "listing_spot_listed": "🟢 Binance Spot-এ listed",
        "listing_neither": "⚪ Binance Alpha/Spot-এ listed নয়",
        "listing_alpha_unknown": "❔ Binance Alpha-তে listed কিনা এখন যাচাই করা যাচ্ছে না",
        "listing_spot_unknown": "❔ Binance Spot-এ listed কিনা এখন যাচাই করা যাচ্ছে না",
        "listing_both_unknown": "❔ Binance Alpha/Spot-এ listed কিনা এখন যাচাই করা যাচ্ছে না",
        "chart_unavailable_token": "📈 <b>{symbol}</b>-এর chart data এখন কোনো যাচাইকৃত source-এ পাওয়া যাচ্ছে না।",
        "hourly_unavailable_token": "🕐 <b>{symbol}</b>-এর ঘণ্টা অনুযায়ী volume data এখন কোনো যাচাইকৃত source-এ পাওয়া যাচ্ছে না।",
        "price_alert_no_feed": "❌ <b>{symbol}</b>-এর জন্য কোনো যাচাইকৃত price source না থাকায় Price Alert তৈরি করা যাচ্ছে না।",
        "price_alert_price_temp_unavailable": "⚠️ এই মুহূর্তে বর্তমান দাম আনা যায়নি (feed আছে — দাম আসলেই ট্র্যাক শুরু হবে)।",
        "whale_no_feed": "ℹ️ <b>{symbol}</b>-এর জন্য কোনো যাচাইকৃত CEX বা DEX source-এ whale / বড় trade তথ্য পাওয়া যাচ্ছে না।\nএর বদলে <b>🔔 Price Alert</b> বা <b>⚡ Spike Alert</b> ব্যবহার করে দেখুন।",
        "spike_no_feed": "❌ <b>{symbol}</b>-এর জন্য কোনো যাচাইকৃত candle বা volume feed না থাকায় Spike Alert তৈরি করা যাচ্ছে না।",
        "whale_edit_side_prompt": "🐋 <b>Trade-এর দিক বেছে নিন — {symbol}</b>\nসর্বনিম্ন পরিমাণ: <b>{amount}</b>",
        "whale_edit_tokens_prompt": "🐋 <b>Watch করা Token ({count}টি)</b>\nতালিকা থেকে সরাতে ট্যাপ করুন, অথবা নতুন যোগ করতে <b>➕ Token যোগ করুন</b> / <b>🔍 খুঁজুন</b> চাপুন:",
        "whale_tokens_saved": "✅ Whale Alert-এর token তালিকা আপডেট হয়েছে ({count}টি)।",
        "btn_turn_off": "⏸️ বন্ধ করুন",
        "btn_turn_on": "✅ চালু করুন",
        "btn_done_tokens": "✅ সম্পন্ন",
        "btn_confirm_delete": "🗑️ হ্যাঁ, মুছুন",
        "btn_admin_source_health": "🩺 সোর্স হেলথ",
        "btn_admin_curated_details": "🗂️ কিউরেটেড ডিটেইলস",
        "btn_admin_kill_switches": "🔌 কিল সুইচ",
        "section_unavailable": "🛠️ <b>{section}</b> মেইনটেন্যান্সের কারণে সাময়িকভাবে বন্ধ আছে। ইভেন্ট সেক্টর ও প্রিমিয়াম স্বাভাবিকভাবে চালু আছে।",
        "tools_menu_title": "🧰 <b>টুলস</b>\nনিচের যেকোনো মার্কেট টুল বেছে নিন:",
        "alerts_menu_title": "🔔 <b>অ্যালার্ট</b>\nআপনার ব্যক্তিগত Price, Whale ও Spike Alert পরিচালনা করুন:",
        "details_menu_title": "📚 <b>ডিটেইলস</b>\nযাচাইকৃত Airdrop, আসন্ন, Project, Backers ও Unlock দেখুন:",
        "token_pick_prompt": "🔥 <b>এখন জনপ্রিয় / বেশি চলছে এমন সব token</b>\nনিচে থেকে একটি বেছে নিন, অথবা <b>🔍 খুঁজুন</b> চেপে যেকোনো token খুঁজুন:",
        "token_pick_prompt_alpha": "🔥 <b>এখন জনপ্রিয় / বেশি চলছে এমন সব token</b>\nনিচে থেকে একটি বেছে নিন, অথবা <b>🔍 খুঁজুন</b> চেপে যেকোনো token খুঁজুন:",
        "search_prompt": "🔍 token-এর নাম, symbol বা contract address লিখো\nউদাহরণ: BNB, Ethereum, 0x8888...",
        "search_results_header": "মিল পাওয়া গেছে {n}টি:",
        "search_suggest_multi": "❌ \"<code>{typed}</code>\" নামে কোনো token নেই।\nআপনি কি এগুলো খুঁজছিলেন?",
        "search_suggest_single": "❌ \"<code>{typed}</code>\" নামে কোনো token নেই।\nআপনি কি \"<b>{sym} ({name})</b>\" খুঁজছিলেন?",
        "search_no_match": "❌ \"<code>{typed}</code>\" নামে কোনো token পাওয়া যায়নি।\nনামটা আবার দেখে Search করো, অথবা নিচের জনপ্রিয় token থেকে বেছে নাও।",
        "search_contract_no_match": "❌ \"<code>{typed}</code>\" contract address-এর কোনো token পাওয়া যায়নি।\nঅনুগ্রহ করে সম্পূর্ণ contract address আবার যাচাই করে খুঁজুন, অথবা নিচের জনপ্রিয় token বেছে নিন।",
        "search_not_found": "❌ <code>{query}</code>-এর সাথে কোনো token মেলেনি।\nসঠিক symbol (যেমন STRN), নাম (যেমন Predict) বা contract address (0x...) লিখে চেষ্টা করুন।",
        "search_invalid": "⚠️ অনুগ্রহ করে সঠিক token নাম, symbol বা contract address লিখুন (১–১২০ অক্ষর)।",
        "data_load_failed": "⚠️ এই মুহূর্তে তথ্য লোড করা যায়নি। কিছুক্ষণ পর আবার চেষ্টা করুন।",
        "token_not_found": "❌ Token পাওয়া যায়নি। <b>🔍 খুঁজুন</b> দিয়ে symbol বা contract খুঁজে দেখুন।",
        "token_offline_badge": "⚠️ অবস্থা: Offline / Delisted (সর্বশেষ জানা তথ্য)",
        "chart_empty": "⚠️ <b>{symbol}</b> ({interval})-এর জন্য এখনো কোনো চার্ট ক্যান্ডেল ডেটা পাওয়া যায়নি।",
        "hourly_short_history": "<i>তথ্য কম (&lt;৬টি সম্পূর্ণ ঘণ্টা) — গুণিতক হিসাব করা হয়নি।</i>",
        "hourly_unit_note": "<i>নোট: Binance Alpha ২৪ ঘণ্টা ভলিউম ইউনিট অনুযায়ী বার স্কেল করা হয়েছে।</i>",
        "alerts_master_summary": "Price Alert: {p} · Whale Alert: {w} · Spike Alert: {s}",
        "price_alert_empty": "🔔 <b>Price Alert</b>\nআপনার কোনো Price Alert সেট করা নেই। নতুন যোগ করতে <b>➕ নতুন Alert</b> চাপুন।",
        "price_alert_dir_prompt": "🔔 <b>নতুন Price Alert — {symbol}</b>\nবর্তমান দাম: <b>{current}</b>\n\nকোন দিকে গেলে জানাবো বেছে নিন:",
        "price_alert_target_prompt": "🔔 <b>{symbol}</b> (এখন <b>{current}</b>)\nদিক: <b>{direction}</b>\n\nআপনার target দাম USD-এ লিখুন (উদাহরণ: <code>{example}</code>):",
        "price_alert_invalid_target": "⚠️ বর্তমান দামের থেকে আলাদা একটি সঠিক ধনাত্মক সংখ্যা লিখুন (যেমন <code>0.07</code> বা <code>125.50</code>)।",
        "price_alert_already_beyond": "⚠️ নোট: বর্তমান দাম ইতিমধ্যেই আপনার target পার করেছে — পরবর্তী চেক-এ alert চলে আসবে।",
        "price_alert_saved": "✅ Price Alert সেভ হয়েছে!\n{summary}",
        "whale_alert_empty": "🐋 <b>Whale Alert</b>\nকোনো Whale Alert সেট করা নেই। সর্বনিম্ন USDT পরিমাণ সেট করতে <b>➕ নতুন Alert</b> চাপুন।",
        "whale_amount_prompt": "🐋 <b>Whale Alert — {symbol}</b>\nসর্বনিম্ন trade পরিমাণ USDT-এ লিখুন (উদাহরণ: <code>10000</code>, সর্বনিম্ন $1,000):",
        "whale_amount_invalid": "⚠️ কমপক্ষে $1,000 থেকে $100,000,000-এর মধ্যে একটি সঠিক সংখ্যা লিখুন।",
        "whale_side_prompt": "🐋 <b>Whale Alert — {symbol}</b>\nসর্বনিম্ন পরিমাণ: <b>{amount}</b>\nকোন ধরনের trade হলে জানাবো বেছে নিন:",
        "whale_saved": "✅ Whale Alert সেভ হয়েছে!\n{summary}",
        "spike_alert_empty": "⚡ <b>Spike Alert</b>\nকোনো Spike Alert সেট করা নেই। % পরিবর্তন ও volume নিয়ম সেট করতে <b>➕ নতুন Alert</b> চাপুন।",
        "spike_pct_prompt": "⚡ <b>Spike Alert — {symbol}</b>\nসর্বনিম্ন কত % পরিবর্তন হলে জানাবো লিখুন (উদাহরণ: <code>5</code> মানে ৫%, সীমা ১–৫০০):",
        "spike_pct_invalid": "⚠️ অনুগ্রহ করে ১ থেকে ৫০০-এর মধ্যে একটি সঠিক সংখ্যা লিখুন (যেমন <code>5</code> বা <code>12.5</code>)।",
        "spike_window_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}%)\nসময়সীমা বেছে নিন:",
        "spike_mult_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}% / {window})\nস্বাভাবিক volume-এর কত গুণ হলে জানাবো লিখুন (যেমন <code>3</code> মানে ৩ গুণ, বা শুধু দামের জন্য <code>1</code>):",
        "spike_mult_invalid": "⚠️ অনুগ্রহ করে ১ থেকে ১০০-এর মধ্যে একটি সংখ্যা লিখুন (যেমন <code>3</code> বা <code>1</code>)।",
        "spike_dir_prompt": "⚡ <b>Spike Alert — {symbol}</b> ({pct}% / {window} / {mult}x)\nদিক বেছে নিন:",
        "spike_saved": "✅ Spike Alert সেভ হয়েছে!\n{summary}",
        "my_alerts_empty": "📋 <b>আমার Alert</b>\nআপনার কোনো alert সেট করা নেই।\n<i>নোট: কোনো alert ফিচার Premium-লক হলে সেভ করা alert মুছে যায় না, সাময়িকভাবে পজ থাকে এবং আনলক হলে আবার চালু হয়।</i>",
        "alert_deleted": "🗑️ Alert মুছে ফেলা হয়েছে।",
        "alert_confirm_delete": "⚠️ এই alert-টি স্থায়ীভাবে মুছে ফেলবেন?",
        "airdrops_empty": "🪂 <b>সাম্প্রতিক Alpha Airdrop</b>\n\nএখনো কোনো যাচাইকৃত airdrop তথ্য নেই।",
        "upcoming_empty": "📅 <b>আসন্ন</b>\n\nএখনো কোনো আসন্ন TGE / সেল / লিস্টিং ঘোষণা হয়নি।",
        "unlock_reminder_saved": "⏰ রিমাইন্ডার সেট হয়েছে! <b>{symbol}</b> unlock ({date})-এর ২৪ ঘণ্টা আগে আপনাকে জানানো হবে।",
        "unlock_no_future": "ℹ️ রিমাইন্ডার সেট করার মতো কোনো আসন্ন unlock তারিখ নেই।",
        "tad_stale_screen": "ℹ️ এই বাটনটি আগের স্ক্রিনের। অনুগ্রহ করে নিচের নতুন মেনু থেকে বেছে নিন:",
        "tad_rate_limited": "⏳ অনুগ্রহ করে আরেকটি লুকআপ বা চার্টের আগে কয়েক সেকেন্ড অপেক্ষা করুন।",
        "coingecko_attr": "তথ্য: CoinGecko",
    },
}


_BN_DIGITS = str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯")


def to_bn_digits(value: int | str) -> str:
    return str(value).translate(_BN_DIGITS)


def normalize_lang(lang: str | None) -> str:
    return "bn" if lang == "bn" else "en"


def t(lang: str | None, key: str, **kwargs: Any) -> str:
    """Lookup localized string by language ('bn' or 'en') and format kwargs."""
    norm = normalize_lang(lang)
    template = STRINGS[norm].get(key) or STRINGS["en"].get(key, key)
    if kwargs:
        return template.format(**kwargs)
    return template
