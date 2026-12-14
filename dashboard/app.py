"""Independent Streamlit dashboard for viewing and managing job applications.

This module reads SQLite directly and handles manual entries, application edits/
deletions, and review-queue resolutions. It intentionally never starts
APScheduler or polls Gmail.
"""

from __future__ import annotations

import html
import importlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import pandas as pd
import streamlit as st

import database.repository as _repo_module
from config.settings import Settings
from services.excel_service import export_applications_to_excel
from services.models import STATUS_VALUES, ApplicationStatus

# Handle Streamlit hot-reloads when database/repository.py changed after server start.
if not hasattr(_repo_module.JobTrackerRepository, "get_email_summary_counts") or not hasattr(
    _repo_module.JobTrackerRepository, "delete_application"
):
    _repo_module = importlib.reload(_repo_module)

JobTrackerRepository = _repo_module.JobTrackerRepository


_STATUS_BADGE_STYLES: dict[str, tuple[str, str]] = {
    "Applied": ("#DBEAFE", "#1E40AF"),
    "Assessment": ("#EDE9FE", "#5B21B6"),
    "Interview": ("#FEF3C7", "#92400E"),
    "Offer": ("#D1FAE5", "#065F46"),
    "Rejected": ("#FEE2E2", "#991B1B"),
    "Withdrawn": ("#F3F4F6", "#374151"),
}


def _inject_custom_css() -> None:
    st.markdown(
        """
        <style>
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 2.5rem;
        }
        .jt-kpi-card {
            background: rgba(148, 163, 184, 0.08);
            border: 1px solid rgba(148, 163, 184, 0.25);
            border-radius: 12px;
            padding: 0.9rem 1rem;
            margin-bottom: 0.5rem;
        }
        .jt-kpi-label {
            font-size: 0.78rem;
            font-weight: 600;
            text-transform: uppercase;
            letter-spacing: 0.04em;
            opacity: 0.75;
            margin-bottom: 0.25rem;
        }
        .jt-kpi-value {
            font-size: 1.65rem;
            font-weight: 700;
            line-height: 1.2;
        }
        .jt-kpi-sub {
            font-size: 0.78rem;
            opacity: 0.7;
            margin-top: 0.2rem;
        }
        .jt-badge {
            display: inline-block;
            padding: 0.2rem 0.65rem;
            border-radius: 999px;
            font-size: 0.78rem;
            font-weight: 600;
            line-height: 1.3;
        }
        .jt-pill-row {
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
            margin: 0.5rem 0 1rem 0;
        }
        .jt-sync-box {
            background: rgba(148, 163, 184, 0.08);
            border: 1px solid rgba(148, 163, 184, 0.25);
            border-radius: 10px;
            padding: 0.65rem 0.8rem;
            font-size: 0.85rem;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _status_badge_html(status: str, count: int | None = None) -> str:
    bg, fg = _STATUS_BADGE_STYLES.get(status, ("#E5E7EB", "#1F2937"))
    label = f"{status}: {count}" if count is not None else status
    return (
        f'<span class="jt-badge" style="background-color:{bg};color:{fg};">'
        f"{html.escape(label)}</span>"
    )


def _kpi_card_html(label: str, value: str, subtext: str = "") -> str:
    sub_html = f'<div class="jt-kpi-sub">{html.escape(subtext)}</div>' if subtext else ""
    return (
        '<div class="jt-kpi-card">'
        f'<div class="jt-kpi-label">{html.escape(label)}</div>'
        f'<div class="jt-kpi-value">{html.escape(value)}</div>'
        f"{sub_html}"
        "</div>"
    )


def _format_local(iso_str: str | None, tz_name: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str


def format_sync_cursor(cursor_ms: int | None, tz_name: str) -> str:
    """Format the stored Gmail sync cursor epoch-ms into the configured local timezone."""
    if cursor_ms is None:
        return "Never synced"
    dt = datetime.fromtimestamp(cursor_ms / 1000.0, tz=timezone.utc)
    return dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M %Z")


def compute_funnel_metrics(summary: dict[str, int]) -> dict[str, float | int]:
    """Compute active pipeline and conversion rate KPIs from status counts."""
    total = summary.get("Total", 0)
    applied = summary.get(ApplicationStatus.APPLIED.value, 0)
    assessment = summary.get(ApplicationStatus.ASSESSMENT.value, 0)
    interview = summary.get(ApplicationStatus.INTERVIEW.value, 0)
    offer = summary.get(ApplicationStatus.OFFER.value, 0)
    rejected = summary.get(ApplicationStatus.REJECTED.value, 0)

    active_pipeline = applied + assessment + interview
    responded = assessment + interview + offer + rejected
    interviews_or_offers = interview + offer

    response_rate = (responded / total * 100.0) if total > 0 else 0.0
    interview_rate = (interviews_or_offers / total * 100.0) if total > 0 else 0.0
    offer_rate = (offer / total * 100.0) if total > 0 else 0.0

    return {
        "total": total,
        "active_pipeline": active_pipeline,
        "responded": responded,
        "interviews_or_offers": interviews_or_offers,
        "offers": offer,
        "response_rate": response_rate,
        "interview_rate": interview_rate,
        "offer_rate": offer_rate,
    }


def _regenerate_excel_safe(repo: JobTrackerRepository, settings: Settings) -> tuple[bool, str]:
    try:
        path = export_applications_to_excel(
            repo=repo,
            excel_path=settings.excel_path,
            timezone_name=settings.timezone,
        )
        return True, f"Workbook updated: {path}"
    except Exception as exc:
        return False, f"SQLite saved, but Excel export failed: {exc}"


def _render_sidebar(
    repo: JobTrackerRepository,
    settings: Settings,
    summary: dict[str, int],
    metrics: dict[str, float | int],
    email_summary: dict[str, int],
) -> None:
    with st.sidebar:
        st.markdown("## 💼 Job Tracker")
        st.caption("Local SQLite + Excel + Gmail Sync")

        if st.button("🔄 Refresh Data", use_container_width=True):
            st.rerun()

        st.divider()
        col_s1, col_s2 = st.columns(2)
        col_s1.metric("Total", int(metrics["total"]))
        col_s2.metric("Active", int(metrics["active_pipeline"]))

        col_s3, col_s4 = st.columns(2)
        col_s3.metric("Reviews", summary.get("Pending Review", 0))
        col_s4.metric("Failed Emails", email_summary.get("failed", 0))

        st.divider()
        st.subheader("Gmail Sync Status")
        cursor_ms = repo.get_sync_cursor_ms()
        last_sync_label = format_sync_cursor(cursor_ms, settings.timezone)
        st.markdown(
            '<div class="jt-sync-box">'
            f"<strong>Last Sync Cursor:</strong><br>{html.escape(last_sync_label)}<br>"
            f"<small>Timezone: {html.escape(settings.timezone)}</small>"
            "</div>",
            unsafe_allow_html=True,
        )
        if cursor_ms is None:
            st.caption("No sync has run yet. Run `python main.py --once` or `--daemon`.")

        st.divider()
        st.subheader("Excel Workbook")
        if st.button("📊 Regenerate Excel Now", use_container_width=True):
            ok, msg = _regenerate_excel_safe(repo, settings)
            if ok:
                st.success(msg)
            else:
                st.warning(msg)

        if settings.excel_path.exists():
            with open(settings.excel_path, "rb") as fh:
                st.download_button(
                    label="⬇️ Download Workbook (.xlsx)",
                    data=fh.read(),
                    file_name=settings.excel_path.name,
                    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    use_container_width=True,
                )
        else:
            st.info("No Excel workbook generated yet.")

        st.divider()
        if settings.enable_external_llm:
            st.success(f"Groq Sync: Enabled (`{settings.groq_model}`)")
        else:
            st.warning(
                "Groq Sync: Disabled (`JOB_TRACKER_ENABLE_EXTERNAL_LLM=false`). "
                "Manual tracking is active."
            )
        st.caption(
            "Background polling runs independently via `python main.py --daemon`."
        )


def _render_applications_tab(
    repo: JobTrackerRepository,
    settings: Settings,
    apps: list[dict],
    summary: dict[str, int],
    metrics: dict[str, float | int],
) -> None:
    k1, k2, k3, k4, k5 = st.columns(5)
    with k1:
        st.markdown(
            _kpi_card_html("Total Applications", str(metrics["total"]), "All sources"),
            unsafe_allow_html=True,
        )
    with k2:
        st.markdown(
            _kpi_card_html(
                "Active Pipeline",
                str(metrics["active_pipeline"]),
                "Applied / Assessment / Interview",
            ),
            unsafe_allow_html=True,
        )
    with k3:
        st.markdown(
            _kpi_card_html(
                "Response Rate",
                f"{metrics['response_rate']:.1f}%",
                f"{metrics['responded']} of {metrics['total']} responded",
            ),
            unsafe_allow_html=True,
        )
    with k4:
        st.markdown(
            _kpi_card_html(
                "Interview Rate",
                f"{metrics['interview_rate']:.1f}%",
                f"{metrics['interviews_or_offers']} reached interview+",
            ),
            unsafe_allow_html=True,
        )
    with k5:
        st.markdown(
            _kpi_card_html(
                "Offer Rate",
                f"{metrics['offer_rate']:.1f}%",
                f"{metrics['offers']} offer(s)",
            ),
            unsafe_allow_html=True,
        )

    pills_html = "".join(
        _status_badge_html(status_val, summary.get(status_val, 0))
        for status_val in STATUS_VALUES
    )
    st.markdown(f'<div class="jt-pill-row">{pills_html}</div>', unsafe_allow_html=True)

    if not apps:
        st.info(
            "No applications recorded yet. Add one in **Add Manual Entry** or run "
            "`python main.py --once`."
        )
        return

    df = pd.DataFrame(apps)
    df["applied_local"] = df["applied_at"].apply(
        lambda x: _format_local(x, settings.timezone)
    )
    df["updated_local"] = df["last_updated_at"].apply(
        lambda x: _format_local(x, settings.timezone)
    )
    df["job_url_clean"] = df["job_url"].apply(
        lambda u: u.strip() if isinstance(u, str) and u.strip().startswith(("http://", "https://")) else None
    )

    col_f1, col_f2, col_f3 = st.columns([2, 2, 1])
    with col_f1:
        search_text = st.text_input(
            "Search company, role, or location",
            placeholder="e.g. Acme, Backend Engineer, Remote",
        ).strip().lower()
    with col_f2:
        status_filter = st.multiselect(
            "Filter by status",
            options=list(STATUS_VALUES),
            default=list(STATUS_VALUES),
        )
    with col_f3:
        source_filter = st.selectbox(
            "Source",
            options=["All", "gmail", "manual"],
            index=0,
        )

    filtered = df[df["status"].isin(status_filter)] if status_filter else df.iloc[0:0]
    if source_filter != "All":
        filtered = filtered[filtered["source"] == source_filter]
    if search_text:
        mask = (
            filtered["company"].str.lower().str.contains(search_text, na=False)
            | filtered["role"].str.lower().str.contains(search_text, na=False)
            | filtered["location"].fillna("").str.lower().str.contains(search_text, na=False)
        )
        filtered = filtered[mask]

    display_df = filtered[
        [
            "id",
            "company",
            "role",
            "status",
            "applied_local",
            "updated_local",
            "location",
            "source",
            "job_url_clean",
        ]
    ].rename(
        columns={
            "id": "ID",
            "company": "Company",
            "role": "Role",
            "status": "Status",
            "applied_local": "Applied",
            "updated_local": "Last Updated",
            "location": "Location",
            "source": "Source",
            "job_url_clean": "Job URL",
        }
    )

    st.caption(f"Showing {len(display_df)} of {len(df)} application(s)")
    st.dataframe(
        display_df,
        use_container_width=True,
        hide_index=True,
        column_config={
            "ID": st.column_config.NumberColumn("ID", width="small"),
            "Job URL": st.column_config.LinkColumn(
                "Job URL",
                display_text="Open Link",
            ),
        },
    )

    st.divider()
    st.subheader("Inspect, Edit, or Delete Application")
    app_options = {
        f"#{a['id']} — {a['company']} | {a['role']} ({a['status']})": a
        for a in apps
    }
    selected_label = st.selectbox("Select application", options=list(app_options.keys()))
    selected_app = app_options[selected_label]
    selected_id = int(selected_app["id"])

    st.markdown(
        f"Current Status: {_status_badge_html(selected_app['status'])} &nbsp; "
        f"<small>Source: <code>{html.escape(selected_app['source'])}</code></small>",
        unsafe_allow_html=True,
    )

    col_edit, col_hist = st.columns([1, 1])
    with col_edit:
        with st.form(key=f"edit_app_{selected_id}"):
            new_company = st.text_input("Company", value=selected_app["company"])
            new_role = st.text_input("Role", value=selected_app["role"])
            new_status = st.selectbox(
                "Status",
                options=list(STATUS_VALUES),
                index=(
                    list(STATUS_VALUES).index(selected_app["status"])
                    if selected_app["status"] in STATUS_VALUES
                    else 0
                ),
            )
            new_location = st.text_input(
                "Location", value=selected_app["location"] or ""
            )
            new_url = st.text_input(
                "Job URL", value=selected_app["job_url"] or ""
            )
            new_notes = st.text_area(
                "Notes", value=selected_app["notes"] or ""
            )
            submitted = st.form_submit_button("💾 Save Changes", use_container_width=True)
            if submitted:
                try:
                    repo.update_application(
                        application_id=selected_id,
                        company=new_company,
                        role=new_role,
                        status=new_status,
                        location=new_location,
                        job_url=new_url,
                        notes=new_notes,
                    )
                    ok, msg = _regenerate_excel_safe(repo, settings)
                    st.session_state["flash_message"] = (
                        ("success", f"Updated #{selected_id} ({new_company}).")
                        if ok
                        else ("warning", f"Updated #{selected_id}. {msg}")
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not update application: {exc}")

        with st.expander("🗑️ Delete Application", expanded=False):
            st.warning(
                f"Permanently delete **#{selected_id} — {selected_app['company']} "
                f"({selected_app['role']})** and its status history?"
            )
            confirm_delete = st.checkbox(
                "I understand this cannot be undone",
                key=f"confirm_del_{selected_id}",
            )
            if st.button(
                "Delete Application",
                type="primary",
                disabled=not confirm_delete,
                key=f"btn_del_{selected_id}",
                use_container_width=True,
            ):
                try:
                    repo.delete_application(selected_id)
                    ok, msg = _regenerate_excel_safe(repo, settings)
                    st.session_state["flash_message"] = (
                        ("success", f"Deleted application #{selected_id}.")
                        if ok
                        else ("warning", f"Deleted application #{selected_id}. {msg}")
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not delete application: {exc}")

    with col_hist:
        st.markdown("**Status History**")
        history = repo.list_status_history(selected_id)
        if not history:
            st.write("No history records.")
        else:
            for item in history:
                prev_s = item["previous_status"] or "Initial"
                ts = _format_local(item["changed_at"], settings.timezone)
                note_part = f" — {item['note']}" if item["note"] else ""
                st.markdown(
                    f"- **{ts}**: `{prev_s}` → **{item['new_status']}** "
                    f"*(via {item['source']})*{note_part}"
                )


def _render_analytics_tab(
    settings: Settings,
    apps: list[dict],
    metrics: dict[str, float | int],
) -> None:
    st.subheader("Pipeline Analytics")
    if not apps:
        st.info("Analytics will appear once you have at least one application.")
        return

    df = pd.DataFrame(apps)
    tz = ZoneInfo(settings.timezone)
    applied_dts = pd.to_datetime(
        df["applied_at"], format="ISO8601", utc=True, errors="coerce"
    )
    df["applied_local_dt"] = applied_dts.dt.tz_convert(tz)

    col_a1, col_a2, col_a3 = st.columns(3)
    col_a1.metric("Response Rate", f"{metrics['response_rate']:.1f}%")
    col_a2.metric("Interview Conversion", f"{metrics['interview_rate']:.1f}%")
    col_a3.metric("Offer Rate", f"{metrics['offer_rate']:.1f}%")

    st.divider()
    col_left, col_right = st.columns([3, 2])
    with col_left:
        st.markdown("**Applications Over Time**")
        granularity = st.radio(
            "Group by",
            options=["Daily", "Monthly"],
            horizontal=True,
            key="analytics_granularity",
        )
        valid_dates = df.dropna(subset=["applied_local_dt"]).copy()
        if valid_dates.empty:
            st.info("No valid application dates available.")
        else:
            if granularity == "Daily":
                valid_dates["period"] = valid_dates["applied_local_dt"].dt.strftime("%Y-%m-%d")
            else:
                valid_dates["period"] = valid_dates["applied_local_dt"].dt.strftime("%Y-%m")
            timeline = (
                valid_dates.groupby("period")
                .size()
                .rename("Applications")
                .sort_index()
            )
            st.bar_chart(timeline)

    with col_right:
        st.markdown("**Status Distribution**")
        status_counts = (
            df["status"]
            .value_counts()
            .reindex(STATUS_VALUES, fill_value=0)
            .rename("Count")
        )
        st.bar_chart(status_counts)

        st.markdown("**Applications by Source**")
        source_counts = df["source"].value_counts().rename_axis("Source").reset_index(name="Count")
        st.dataframe(source_counts, use_container_width=True, hide_index=True)


def _render_manual_tab(repo: JobTrackerRepository, settings: Settings) -> None:
    st.subheader("Add Application Manually")
    st.caption(
        "Use this for applications older than the initial Gmail lookback window "
        "or applications tracked outside Gmail."
    )
    with st.form("manual_application_form", clear_on_submit=True):
        col1, col2 = st.columns(2)
        with col1:
            company = st.text_input("Company *", placeholder="e.g. Acme Corp")
            role = st.text_input("Role *", placeholder="e.g. Software Engineer")
            status = st.selectbox("Status", options=list(STATUS_VALUES), index=0)
        with col2:
            applied_date = st.date_input(
                "Applied Date", value=datetime.now(ZoneInfo(settings.timezone)).date()
            )
            location = st.text_input("Location", placeholder="e.g. Remote / Bengaluru")
            job_url = st.text_input("Job URL", placeholder="https://...")
        notes = st.text_area("Notes", placeholder="Referral, recruiter name, etc.")
        submit_manual = st.form_submit_button("➕ Add Application")

        if submit_manual:
            try:
                applied_dt = datetime.combine(
                    applied_date,
                    datetime.min.time(),
                    tzinfo=ZoneInfo(settings.timezone),
                ).astimezone(timezone.utc)
                new_id = repo.create_manual_application(
                    company=company,
                    role=role,
                    status=status,
                    applied_at=applied_dt,
                    location=location,
                    job_url=job_url,
                    notes=notes,
                )
                ok, msg = _regenerate_excel_safe(repo, settings)
                st.session_state["flash_message"] = (
                    ("success", f"Created manual application #{new_id} for {company} ({role}).")
                    if ok
                    else ("warning", f"Created manual application #{new_id}. {msg}")
                )
                st.rerun()
            except Exception as exc:
                st.error(f"Could not create application: {exc}")


def _render_reviews_tab(
    repo: JobTrackerRepository,
    settings: Settings,
    apps: list[dict],
) -> None:
    st.subheader("Ambiguous Matches & Low-Confidence Emails")
    reviews = repo.list_pending_reviews()

    if not reviews:
        st.success("Review queue is empty.")
        return

    for item in reviews:
        rid = int(item["id"])
        cand_ids = json.loads(item["candidate_application_ids"] or "[]")
        with st.expander(
            f"Review #{rid}: {item['proposed_company'] or 'Unknown Company'} — "
            f"{item['subject'] or '(no subject)'}",
            expanded=True,
        ):
            st.write(
                f"**From:** `{item['sender']}` | "
                f"**Received:** {_format_local(item['received_at'], settings.timezone)} | "
                f"**Reason:** `{item['reason']}` | "
                f"**Confidence:** `{item['confidence']}`"
            )
            st.write(
                f"**Proposed:** Company=`{item['proposed_company']}`, "
                f"Role=`{item['proposed_role']}`, Status=`{item['proposed_status']}`"
            )

            col_a, col_b, col_c = st.columns(3)
            with col_a:
                st.markdown("**Merge into existing**")
                if apps:
                    ordered_apps = sorted(
                        apps,
                        key=lambda a: (0 if a["id"] in cand_ids else 1, -a["id"]),
                    )
                    target_map = {
                        f"#{a['id']} {a['company']} - {a['role']} ({a['status']})": int(a["id"])
                        for a in ordered_apps
                    }
                    chosen_target = st.selectbox(
                        "Target Application",
                        options=list(target_map.keys()),
                        key=f"merge_target_{rid}",
                    )
                    merge_status = st.selectbox(
                        "Status to apply",
                        options=list(STATUS_VALUES),
                        index=(
                            list(STATUS_VALUES).index(item["proposed_status"])
                            if item["proposed_status"] in STATUS_VALUES
                            else 0
                        ),
                        key=f"merge_status_{rid}",
                    )
                    if st.button("Merge", key=f"btn_merge_{rid}"):
                        try:
                            repo.resolve_review_item(
                                review_id=rid,
                                action="merge",
                                target_application_id=target_map[chosen_target],
                                status=merge_status,
                            )
                            ok, msg = _regenerate_excel_safe(repo, settings)
                            st.session_state["flash_message"] = (
                                ("success", f"Merged review #{rid}.")
                                if ok
                                else ("warning", f"Merged review #{rid}. {msg}")
                            )
                            st.rerun()
                        except Exception as exc:
                            st.error(str(exc))
                else:
                    st.info("No existing applications to merge into.")

            with col_b:
                st.markdown("**Create new application**")
                c_comp = st.text_input(
                    "Company",
                    value=item["proposed_company"] or "",
                    key=f"new_comp_{rid}",
                )
                c_role = st.text_input(
                    "Role",
                    value=item["proposed_role"] or "Unspecified Role",
                    key=f"new_role_{rid}",
                )
                c_status = st.selectbox(
                    "Status",
                    options=list(STATUS_VALUES),
                    index=(
                        list(STATUS_VALUES).index(item["proposed_status"])
                        if item["proposed_status"] in STATUS_VALUES
                        else 0
                    ),
                    key=f"new_status_{rid}",
                )
                if st.button("Create New", key=f"btn_new_{rid}"):
                    try:
                        repo.resolve_review_item(
                            review_id=rid,
                            action="create_new",
                            company=c_comp,
                            role=c_role,
                            status=c_status,
                        )
                        ok, msg = _regenerate_excel_safe(repo, settings)
                        st.session_state["flash_message"] = (
                            ("success", f"Created application from review #{rid}.")
                            if ok
                            else ("warning", f"Created application from review #{rid}. {msg}")
                        )
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))

            with col_c:
                st.markdown("**Ignore email**")
                st.write("Mark as non-job or duplicate without changing applications.")
                if st.button("Dismiss", key=f"btn_dismiss_{rid}"):
                    try:
                        repo.resolve_review_item(review_id=rid, action="dismiss")
                        st.session_state["flash_message"] = ("info", f"Dismissed review #{rid}.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))


def _render_email_monitoring_tab(
    repo: JobTrackerRepository,
    settings: Settings,
    email_summary: dict[str, int],
) -> None:
    st.subheader("Email Processing & Privacy Gate Audit")

    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Total Logged", email_summary["total"])
    m2.metric("Processed", email_summary["processed"])
    m3.metric("Privacy Blocked", email_summary["privacy_blocked"])
    m4.metric("Review Needed", email_summary["review_needed"])
    m5.metric("Failed (Retryable)", email_summary["failed"])

    emails = repo.list_recent_emails(limit=250)
    if not emails:
        st.info("No emails processed yet.")
        return

    failed_emails = [e for e in emails if e["processing_state"] == "failed"]
    if failed_emails:
        st.error(
            f"⚠️ {len(failed_emails)} email(s) failed extraction and will be retried on the next worker poll."
        )
        with st.expander("View Failed Email Errors", expanded=True):
            for fe in failed_emails:
                ts = _format_local(fe["received_at"], settings.timezone)
                st.markdown(
                    f"- **{ts}** | `{fe['subject'] or '(no subject)'}` "
                    f"(`{fe['gmail_message_id']}`): {fe['error_message'] or 'Unknown error'}"
                )

    email_df = pd.DataFrame(emails)
    email_df["received_local"] = email_df["received_at"].apply(
        lambda x: _format_local(x, settings.timezone)
    )

    col_e1, col_e2, col_e3 = st.columns([2, 1, 1])
    with col_e1:
        email_search = st.text_input(
            "Search sender or subject",
            placeholder="e.g. greenhouse, interview",
            key="email_log_search",
        ).strip().lower()
    with col_e2:
        state_options = sorted(email_df["processing_state"].dropna().unique().tolist())
        state_filter = st.multiselect(
            "Processing state",
            options=state_options,
            default=state_options,
            key="email_state_filter",
        )
    with col_e3:
        privacy_options = sorted(email_df["privacy_decision"].dropna().unique().tolist())
        privacy_filter = st.multiselect(
            "Privacy decision",
            options=privacy_options,
            default=privacy_options,
            key="email_privacy_filter",
        )

    filtered_emails = email_df[
        email_df["processing_state"].isin(state_filter)
        & email_df["privacy_decision"].isin(privacy_filter)
    ]
    if email_search:
        e_mask = (
            filtered_emails["sender"].fillna("").str.lower().str.contains(email_search, na=False)
            | filtered_emails["subject"].fillna("").str.lower().str.contains(email_search, na=False)
        )
        filtered_emails = filtered_emails[e_mask]

    st.caption(f"Showing {len(filtered_emails)} of {len(email_df)} logged email(s)")
    st.dataframe(
        filtered_emails[
            [
                "gmail_message_id",
                "received_local",
                "sender",
                "subject",
                "privacy_decision",
                "classification",
                "extracted_status",
                "processing_state",
                "error_message",
            ]
        ].rename(
            columns={
                "gmail_message_id": "Message ID",
                "received_local": "Received",
                "sender": "Sender",
                "subject": "Subject",
                "privacy_decision": "Privacy Gate",
                "classification": "Classification",
                "extracted_status": "Status",
                "processing_state": "State",
                "error_message": "Error",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )


def main() -> None:
    st.set_page_config(
        page_title="AI Job Application Tracker",
        page_icon="💼",
        layout="wide",
    )
    _inject_custom_css()

    settings = Settings()
    repo = JobTrackerRepository(settings.database_path)
    repo.init_schema()

    st.title("💼 AI Job Application Tracker")
    st.caption(
        f"Database: `{settings.database_path}` | Timezone: `{settings.timezone}`"
    )

    flash = st.session_state.pop("flash_message", None)
    if flash:
        level, text = flash
        if level == "success":
            st.success(text)
        elif level == "warning":
            st.warning(text)
        else:
            st.info(text)

    summary = repo.get_summary_counts()
    metrics = compute_funnel_metrics(summary)
    email_summary = repo.get_email_summary_counts()
    apps = repo.list_applications()

    _render_sidebar(repo, settings, summary, metrics, email_summary)

    tab_apps, tab_analytics, tab_manual, tab_reviews, tab_emails = st.tabs([
        f"Applications ({metrics['total']})",
        "Analytics",
        "Add Manual Entry",
        f"Review Queue ({summary['Pending Review']})",
        f"Email Monitoring ({email_summary['total']})",
    ])

    with tab_apps:
        _render_applications_tab(repo, settings, apps, summary, metrics)

    with tab_analytics:
        _render_analytics_tab(settings, apps, metrics)

    with tab_manual:
        _render_manual_tab(repo, settings)

    with tab_reviews:
        _render_reviews_tab(repo, settings, apps)

    with tab_emails:
        _render_email_monitoring_tab(repo, settings, email_summary)


if __name__ == "__main__":
    main()
