"""Learner order detail (N-1.2) + the completion moment (N-1.3/N-1.4).

Routes (all on the ``futurematch`` blueprint, login required, owner only):

* ``GET  /min-ordre/<order_id>``              status, history, vendor, date, actions
* ``POST /min-ordre/<order_id>/handling``     every action of the order page (change request,
                                              attendance report, resolving a supplier change)
* ``POST /min-ordre/<order_id>/annuller``     cancel (budget refunded exactly once)
* ``POST /min-ordre/<order_id>/gennemfoert``  "Markér som gennemført"
* ``POST /min-ordre/<order_id>/kompetencer``  save the skills the learner accepted
* ``GET  /min-ordre/<order_id>/kalender.ics`` add to calendar

A manager who opens a colleague's order link is sent to the HR order page, and
anybody else gets a 404 (never a hint that the order exists).
"""

from __future__ import annotations

import logging

from flask import (abort, current_app, flash, jsonify, redirect, render_template,
                   request, Response, session, url_for)

import order_lifecycle as lc
import order_timing

logger = logging.getLogger(__name__)


def _ctx():
    from order_service import OrderContext
    return OrderContext.from_session(source="web")


def _load(order_id):
    """(row, actors) for the session user, or (None, set())."""
    import order_service
    ctx = _ctx()
    row = order_service.get_order(ctx, order_id)
    if not row:
        return None, set(), ctx
    return row, order_service.actors_for(ctx, row), ctx


def _wants_json():
    return request.is_json or request.accept_mimetypes.best == "application/json" \
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _can_cancel(status):
    return lc.normalize_status(status) in lc.OPEN_STATUSES


def _learning_context(row, moment):
    """Only on the owner's page. Goal titles never enter the shared order or supplier view."""
    from competency import canonical_skill
    from app1.user_profile_db import get_skills
    import learning_path_service
    import order_service
    import talent_service

    username = session["user"]
    user_id, company_id = session.get("user_id"), session.get("company_id")
    if moment:
        try:
            levels = {canonical_skill(s["skill_name"]).casefold(): s["skill_level"] for s in get_skills(username)}
            for skill in moment.get("skill_proposals") or []:
                skill["saved_level"] = levels.get(canonical_skill(skill["name"]).casefold())
        except Exception:
            current_app.logger.debug("Skill snapshot unavailable", exc_info=True)
    links = []
    if not user_id or company_id != row.get("company_id"):
        return links
    cur = order_service._dict_cursor(order_service._get_connection())
    try:
        if company_id:
            for goal in talent_service.goals(cur, company_id, user_id):
                if any(a.get("order_id") == row["order_id"] for a in goal["actions"]):
                    links.append((goal["title"], url_for("futurematch.learning_goals", _anchor="goal-%s" % goal["goal_id"])))
    except Exception:
        current_app.logger.debug("Linked goals unavailable", exc_info=True)
    try:
        if moment:
            paths = learning_path_service.paths_for_learner(cur, username, user_id, company_id)
            for path in paths:
                if not any(s.get("order_id") == row["order_id"] or
                           any(c["handle"] == row.get("product_handle") for c in s.get("courses", []))
                           for s in path["steps"]):
                    continue
                target = path["url"] if path["kind"] == "assigned" else url_for("learning.my_paths", _anchor="personal-%s" % path["id"])
                next_step = next((s for s in path["steps"] if not s["done"]), None)
                label = path["title"] + (" · " + next_step["title"] if next_step and not path["completed"] else "")
                links.append((label, target))
    except Exception:
        current_app.logger.debug("Linked paths unavailable", exc_info=True)
    finally:
        cur.close()
    return links


def register_learner_order_routes(bp):
    @bp.route("/min-ordre/<order_id>")
    def my_order(order_id):
        if not session.get("user"):
            flash("Log ind for at se din bestilling.", "danger")
            return redirect(url_for("auth.login"))
        row, actors, _ = _load(order_id)
        if not row:
            abort(404)
        if "owner" not in actors:
            if {"manager", "admin"} & actors:
                return redirect(url_for("hr_dashboard.company_order_details", order_id=order_id))
            abort(404)

        import order_service
        history = order_service.get_history(_ctx(), order_id)
        status = lc.normalize_status(row.get("status"))
        moment = None
        if status == lc.COMPLETED:
            import completion_service
            moment = completion_service.completion_moment(row)
        vendor_name = ""
        try:
            import catalog_service
            product = catalog_service.get_product(row.get("product_handle"))
            vendor_name = (product or {}).get("vendor") or ""
        except Exception:
            pass
        from fulfillment_routes import order_sections
        sections = order_sections(_ctx(), row, post_url=url_for("futurematch.my_order_action", order_id=order_id))
        fulfillment = sections["fulfillment"]
        pending_change = sections["pending_change"]
        reported = sections["completion_state"] == "reported"
        return render_template(
            "fm/my_order.html", fulfillment=fulfillment, sections=sections,
            order=row,
            assignment=order_service.assignment_info(row),
            status=status,
            status_label=lc.status_label(status),
            status_tone=lc.STATUS_TONES[status],
            history=history,
            vendor_name=vendor_name,
            can_cancel=status in (lc.PENDING_APPROVAL, lc.APPROVED) and not pending_change,
            can_request_change=sections["show"]["change_request"],
            pending_change=pending_change,
            completion_reported=reported and status == lc.BOOKED,
            has_date=bool(row.get("variant_date")),
            learning_links=_learning_context(row, moment),
            moment=moment,
            just_completed=request.args.get("completed") == "1" and status == lc.COMPLETED,
            billing_label=lc.BILLING_LEARNER_LABELS[lc.normalize_billing(row.get("billing_status"))],
            status_labels=lc.STATUS_LABELS_SHORT,
        )

    @bp.route("/min-ordre/<order_id>/handling", methods=["POST"])
    def my_order_action(order_id):
        """Every learner action of the order page (change request, attendance report,
        resolving a supplier change) through the one shared action handler."""
        if not session.get("user"):
            flash("Log ind for at se din bestilling.", "danger")
            return redirect(url_for("auth.login"))
        row, actors, ctx = _load(order_id)
        if not row or "owner" not in actors:
            abort(404)
        from fulfillment_routes import flash_result, perform_action
        result, anchor = perform_action(ctx, order_id, request.form)
        flash_result(result)
        return redirect(url_for("futurematch.my_order", order_id=order_id) + ("#" + anchor if anchor else ""))

    @bp.route("/min-ordre/<order_id>/annuller", methods=["POST"])
    def my_order_cancel(order_id):
        if not session.get("user"):
            return jsonify({"success": False, "message": "Log ind først."}), 401
        import order_service
        reason = (request.form.get("reason") or (request.get_json(silent=True) or {}).get("reason") or "").strip()
        res = order_service.cancel_order(_ctx(), order_id, reason=reason or None)
        if _wants_json():
            code = 200 if res.get("success") else (404 if res.get("error") == "not_found" else 400)
            return jsonify(res), code
        if res.get("success"):
            # A request for a booked order is news, not a completed cancellation.
            flash(res.get("message") or "Din bestilling er annulleret.", "info" if res.get("requested") else "success")
        else:
            flash(res.get("message") or "Bestillingen kunne ikke annulleres.", "danger")
        return redirect(url_for("futurematch.my_order", order_id=order_id))

    @bp.route("/min-ordre/<order_id>/gennemfoert", methods=["POST"])
    def my_order_complete(order_id):
        if not session.get("user"):
            return jsonify({"success": False, "message": "Log ind først."}), 401
        from order_fulfillment import report_completion
        note = (request.form.get('evidence_note') or (request.get_json(silent=True) or {}).get('evidence_note') or '').strip()
        if not note:
            msg = "Skriv kort, hvad du har gennemført, så HR kan bekræfte deltagelsen."
            if _wants_json():
                return jsonify({"success": False, "error": "note_required", "message": msg}), 400
            flash(msg, "danger")
            return redirect(url_for("futurematch.my_order", order_id=order_id))
        res = report_completion(_ctx(), order_id, note=note, evidence_url=request.form.get('evidence_url',''))
        if _wants_json():
            code = 200 if res.get("success") else (404 if res.get("error") == "not_found" else 400)
            return jsonify(res), code
        if res.get("success"):
            flash(res.get("message") or "Deltagelsen er registreret.", "success")
            return redirect(url_for("futurematch.my_order", order_id=order_id))
        flash(res.get("message") or "Kurset kunne ikke markeres som gennemført.", "danger")
        return redirect(url_for("futurematch.my_order", order_id=order_id))

    @bp.route("/min-ordre/<order_id>/kompetencer", methods=["POST"])
    def my_order_skills(order_id):
        if not session.get("user"):
            return jsonify({"success": False, "message": "Log ind først."}), 401
        row, actors, ctx = _load(order_id)
        if not row or "owner" not in actors:
            return jsonify({"success": False, "message": "Ordren blev ikke fundet."}), 404
        if lc.normalize_status(row.get("status")) != lc.COMPLETED:
            return jsonify({"success": False, "message": "Kurset er ikke gennemført endnu."}), 400
        data = request.get_json(silent=True) or {}
        choices = data.get("skills") or []
        if not isinstance(choices, list) or not choices:
            return jsonify({"success": False, "message": "Vælg mindst én kompetence."}), 400
        import completion_service
        out = completion_service.apply_skill_choices(
            session.get("user"), choices[:10], company_id=ctx.company_id,
            user_id=ctx.user_id, order_id=row.get("id"))
        return jsonify({"success": out["saved"] > 0, **out,
                        "message": "%d kompetence(r) tilføjet til din profil." % out["saved"]})

    @bp.route("/min-kalender.ics")
    def my_calendar():
        """Download the learner's own upcoming courses and deadlines (.ics).
        Strictly the session user's orders - never a colleague's."""
        if not session.get("user"):
            return redirect(url_for("auth.login"))
        events = []
        try:
            import MySQLdb.cursors
            from calendar_service import build_ics_feed
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute(
                """SELECT co.order_id, co.product_title, co.variant_date, co.variant_location,
                          co.completion_deadline, co.status, d.booking_json
                   FROM course_orders co
                   LEFT JOIN course_order_details d ON d.order_id = co.order_id
                   WHERE (co.username = %s OR (co.user_id IS NOT NULL AND co.user_id = %s))
                     AND co.status IN ('approved', 'booked')
                   ORDER BY co.created_at DESC LIMIT 100""",
                (session.get("user"), session.get("user_id")))
            for r in cur.fetchall() or []:
                link = request.url_root.rstrip("/") + url_for("futurematch.my_order", order_id=r["order_id"])
                # The booked start (with time) wins over the human session label.
                booked_start = order_timing.booking_start_text(r)
                if booked_start or r.get("variant_date"):
                    events.append({"title": "Kursus: %s" % r["product_title"], "start": booked_start or r["variant_date"],
                                   "location": r.get("variant_location") or "", "url": link,
                                   "uid": "kursus-%s@futurematch" % r["order_id"]})
                elif r.get("completion_deadline"):
                    events.append({"title": "Frist: %s" % r["product_title"], "start": r["completion_deadline"],
                                   "url": link, "uid": "frist-%s@futurematch" % r["order_id"]})
            cur.close()
            ics = build_ics_feed(events, cal_name="Min læring")
        except Exception as e:
            logger.warning("learner_orders: calendar failed: %s", e)
            abort(404)
        resp = Response(ics, mimetype="text/calendar")
        resp.headers["Content-Disposition"] = 'attachment; filename="min-laering.ics"'
        return resp

    @bp.route("/min-ordre/<order_id>/kalender.ics")
    def my_order_ics(order_id):
        if not session.get("user"):
            return redirect(url_for("auth.login"))
        row, actors, _ = _load(order_id)
        if not row or "owner" not in actors:
            abort(404)
        try:
            from order_calendar import build
            import order_fulfillment
            _, ics = build(row, order_fulfillment.booking_for(order_id))
        except Exception as e:
            logger.warning("learner_orders: ics failed: %s", e)
            abort(404)
        if not ics:
            abort(404)
        resp = Response(ics, mimetype="text/calendar")
        resp.headers["Content-Disposition"] = 'attachment; filename="kursus-%s.ics"' % str(order_id)[:8]
        return resp
