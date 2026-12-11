"""Review interface for saved previews; price amounts cannot be edited here."""
from decimal import Decimal

from ui_run_display import application_rows, hold_reason, local_time, price_change, status_label, preview_label, pricing_rule_label

from review_guard import apply_review, read_snapshot, set_pin, list_previews


def render_review(st, folder):
    st.subheader("Review proposed price changes")
    st.caption("Select complete condition groups. Prices come from the saved preview and are checked again before applying.")
    if "guarded_review_result" in st.session_state:
        saved_result = st.session_state["guarded_review_result"]
        results = saved_result["rows"]
        st.caption(f"Last application results · Preview {saved_result['run_id'][:12]}")
        confirmed = sum(r["status"] == "APPLIED_AND_VERIFIED" for r in results)
        if results and confirmed == len(results):
            st.success(f"Applied and independently verified {confirmed} variant prices.")
        else:
            st.warning(f"Verified {confirmed} of {len(results)} selected updates. Check each result before starting a new preview.")
        try:
            applied_snapshot = read_snapshot(folder, saved_result["run_id"])
        except Exception:
            applied_snapshot = {}
            st.warning("Product details for this applied preview are unavailable. Variant IDs remain in the results.")
        st.dataframe(application_rows(results, applied_snapshot), hide_index=True, width="stretch",
                     column_config={"Variant ID": None})
        with st.expander("Technical application results"):
            st.dataframe(results, hide_index=True, width="stretch")
    from automation_store import cycle_active
    if cycle_active(folder):
        st.info("An automation cycle is running. Review and application are available after it finishes.")
        return
    from cycle_review import render_cycle_review
    render_cycle_review(st, folder)
    try:
        data = read_snapshot(folder)
        previews = list_previews(folder)
        if len(previews) > 1:
            labels = {run_id: preview_label(label) for run_id, label in previews}
            options = [data["run_id"]] + [run_id for run_id, _ in previews if run_id != data["run_id"]]
            chosen = st.selectbox("Saved preview", options, format_func=lambda run_id: labels.get(run_id, "Latest preview"), key="saved_review_preview")
            data = read_snapshot(folder, chosen)
    except FileNotFoundError:
        st.info("Run a new preview to create a complete review snapshot. Older report rows cannot be applied.")
        return
    except Exception as error:
        st.error(f"Cannot read preview: {error}")
        return
    held = [dict(Model=r.get("model", ""), Storage=r.get("storage", ""),
                 Colour=r.get("color", ""), Condition=r.get("condition", ""),
                 Status=status_label(r.get("status", "")), Details=hold_reason(r.get("reason", "")))
            for r in data.get("reports", {}).values()
            if r.get("status") in {"HOLD", "HOLD_APPROVAL", "ERROR", "NO_CANDIDATE"}]
    if held:
        st.warning(f"{len(held):,} {'item needs' if len(held) == 1 else 'items need'} attention in this preview. Held items cannot be applied; the grade-group checks still apply.")
        st.dataframe(held, hide_index=True, width="stretch")
        with st.expander("Technical hold details"):
            st.dataframe([r for r in data["reports"].values()
                          if r.get("status") in {"HOLD", "HOLD_APPROVAL", "ERROR", "NO_CANDIDATE"}],
                         hide_index=True, width="stretch")
    if data["state"] != "COMPLETE":
        st.info(f"Preview state: {data['state']}. Only a completed, unused preview can be applied.")
        return
    st.caption(f"Preview: {data['run_id'][:12]} · Completed: {local_time(data['finished_at'])}")
    pending = [p for vid, p in data["proposals"].items()
               if data["reports"].get(vid, {}).get("status") == "PREVIEW"
               and Decimal(p["proposed_price_cad"]) != Decimal(p["current_shopify_price_cad"])]
    if not pending:
        st.info("No accepted price changes in this preview.")
        return
    st.caption(f"{len(pending):,} proposed {'change' if len(pending) == 1 else 'changes'} · All amounts are CAD. Positive change means an increase; negative means a decrease.")
    from amazon_grade_policy import POLICY
    single_amazon = False
    if data.get("pricing_policy") != POLICY:
        single_amazon = st.checkbox("Update only one Amazon Excellent variant", value=False,
                                    key="single_amazon_" + data["run_id"])
    else:
        st.info("Amazon grade pricing: review all changed conditions together. Lower grades are calculated from verified Excellent; a missing Excellent anchor keeps the group unchanged.")
    if single_amazon:
        st.info("Select exactly one exact-colour Amazon Excellent offer. Other grades stay at their live prices; the grade gap is checked before applying.")
        pending = [p for p in pending if p.get("condition") == "Excellent"
                   and p.get("pricing_basis") == "EXACT_COLOUR"
                   and p.get("source_variant_id") == p["variant_id"]]
        if not pending:
            st.info("This preview has no eligible single Amazon Excellent change.")
            return
    select_all = st.checkbox("Select all changes in this preview", key="review_all_" + data["run_id"])
    rows = [dict(Select=select_all, Model=p["model"], Storage=p["storage"], Colour=p["color"],
                 Condition=p["condition"], Previous=p["current_shopify_price_cad"],
                 Proposed=p["proposed_price_cad"], Change=price_change(p["current_shopify_price_cad"], p["proposed_price_cad"]), Rule=pricing_rule_label(p["pricing_basis"]),
                 Reason=data["reports"][p["variant_id"]].get("reason", ""),
                 variant_id=p["variant_id"]) for p in pending]
    with st.form("guarded_review_" + data["run_id"]):
        edited = st.data_editor(rows, hide_index=True, width="stretch",
                                disabled=[key for key in rows[0] if key != "Select"],
                                column_config={"variant_id": None, "Previous": "Current (CAD)",
                                               "Proposed": "Proposed (CAD)", "Change": "Change (CAD)"})
        confirm = st.checkbox("I approve applying the selected preview prices to the live Shopify store.")
        submitted = st.form_submit_button("Apply selected preview prices")
    if submitted:
        if not confirm:
            st.error("Confirm live application before submitting.")
            return
        selections = [dict(variant_id=row["variant_id"], price=row["Proposed"]) for row in edited if row["Select"]]
        try:
            with st.spinner("Validating preview evidence, current Shopify prices and grade groups..."):
                if single_amazon:
                    results = apply_review(folder, data["run_id"], selections, single_amazon=True)
                else:
                    results = apply_review(folder, data["run_id"], selections)
        except Exception as error:
            st.error(f"Application stopped: {error}")
            return
        st.session_state["guarded_review_result"] = dict(run_id=data["run_id"], rows=results)
        st.cache_data.clear()
        st.rerun()


def render_pins(st, folder, searches):
    st.subheader("Pin variants")
    st.caption("Pinned variants are excluded from automatic pricing. Manual price overrides are disabled while guarded Review is enabled.")
    if searches.empty:
        return
    rows = searches.fillna("").astype(str).to_dict("records")
    models = sorted({row["product_title"] for row in rows})
    model = st.selectbox("Model to pin", models, key="guard_pin_model")
    peers = {row["variant_id"]: row for row in rows if row["product_title"] == model}
    vid = st.selectbox("Variant to pin", list(peers), index=None, placeholder="Choose a variant",
                       format_func=lambda key: " | ".join(peers[key][field] for field in ("storage", "color", "condition")), key="guard_pin_variant")
    if vid is None:
        return
    import json
    from pathlib import Path
    try:
        path = Path(folder) / "pinned_variants.json"
        pins = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(pins, dict):
            raise ValueError("Invalid pin settings.")
    except Exception as error:
        st.error(str(error))
        return
    with st.form("guard_pin_" + vid):
        enabled = st.checkbox("Exclude this variant from automated pricing", value=vid in pins)
        save = st.form_submit_button("Save pin setting")
    if save:
        try:
            set_pin(folder, vid, enabled)
        except Exception as error:
            st.error(str(error))
        else:
            st.success("Pin setting saved. No Shopify price was changed.")
