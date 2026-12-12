"""
HR Dashboard - Advanced Employee Management & Analytics
Enterprise-grade HR tools for managing employee learning and development
"""

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, current_app, jsonify
import MySQLdb.cursors
from datetime import datetime, timedelta, date
import json
import re
from collections import defaultdict
import csv
import io

from perf_cache import ttl_cache
from auth_decorators import require_capability, can, department_scope

# k-anon helpers for small-cohort suppression on per-requirement breakdowns.
# Guarded import: a missing k-anon module must NEVER crash an HR dashboard render
# (mirrors insights_engine.py). Without it the visuals still compute, but the
# per-requirement at-risk bar is then suppressed entirely (fail-closed) so we can
# never expose a sub-k cohort just because the helper failed to load.
try:
    import kanon as _kanon
except Exception:  # pragma: no cover - boot-safety guard
    _kanon = None

def _parse_when(value):
    """datetime from a datetime/date/'YYYY[-MM[-DD]]' string, else None."""
    if value is None or value == '':
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())
    s = str(value).strip()[:10]
    for fmt in ('%Y-%m-%d', '%Y-%m', '%Y'):
        try:
            return datetime.strptime(s[:len(datetime.now().strftime(fmt))], fmt)
        except ValueError:
            continue
    return None


NO_DEPARTMENT_LABEL = 'Uden afdeling'


def _kanon_department_rows(rows, count_key):
    """Drop per-department rows whose cohort (``count_key``) is below k.

    Used for the department breakdowns that feed charts and tables on the HR
    analytics pages, so a one- or two-person department can never be read off
    an "aggregate" bar. Rows get a display label under ``department_label``
    (NULL/empty department -> 'Uden afdeling'). Fails closed: without the
    k-anon helper nothing is shown. Returns ``(rows, note_da_or_None)``.
    """
    rows = [dict(r) for r in (rows or []) if isinstance(r, dict)]
    for r in rows:
        r['department_label'] = (str(r.get('department') or '').strip() or NO_DEPARTMENT_LABEL)
    if not rows:
        return [], None
    if _kanon is None:
        return [], 'Afdelinger er skjult af hensyn til anonymitet'
    try:
        kept, note = _kanon.suppress_small_groups(rows, count_key)
        kept = [r for r in kept if isinstance(r, dict) and count_key in r]
        return kept, (note.get('note_da') if note and note.get('suppressed') else None)
    except Exception:
        return [], 'Afdelinger er skjult af hensyn til anonymitet'


def _dense_daily_series(counts_by_day, days, end=None):
    """Fill a {date: value} map into a gap-free daily series ending today.

    A day without activity is a real zero, not a missing point: plotting only
    the days that have rows squeezes quiet weeks out of the time axis and makes
    a trend look steadier than it is. Returns ``(iso_dates, values)``.
    """
    end = end or date.today()
    norm = {}
    for k, v in (counts_by_day or {}).items():
        d = k.date() if isinstance(k, datetime) else k
        if isinstance(d, str):
            try:
                d = datetime.strptime(d[:10], '%Y-%m-%d').date()
            except ValueError:
                continue
        if isinstance(d, date):
            norm[d] = norm.get(d, 0) + (v or 0)
    out_days, out_vals = [], []
    for i in range(int(days) - 1, -1, -1):
        d = end - timedelta(days=i)
        out_days.append(d.isoformat())
        out_vals.append(norm.get(d, 0))
    return out_days, out_vals


def create_hr_dashboard_blueprint():
    hr_dashboard_bp = Blueprint('hr_dashboard', __name__, template_folder='templates')

    def require_hr_access():
        """Ensure user has HR management permissions.

        Platform admins (role == 'admin') who are impersonating a tenant
        (session['admin_acting_company_id'] set) are allowed through — the acting
        company is resolved in get_company_context. (Security hardening such as
        read-only impersonation is tracked separately.)
        """
        if 'user' not in session:
            flash("Log ind for at bruge HR-funktionerne.", "danger")
            return redirect(url_for('auth.login'))

        if session.get('role') == 'admin' and session.get('admin_acting_company_id'):
            return None

        if not session.get('company_id') or not can('hr.view'):
            flash("Du har ikke adgang til HR-funktionerne.", "danger")
            return redirect(url_for('dashboard.dashboard'))
        return None

    def require_hr_manager_access(as_json=False, cap='hr.manage'):
        """Capability guard for HR *administration* (S-1.6 / S-2.3).

        Department heads pass require_hr_access (department-scoped views) but
        may not reset passwords, deactivate users, edit budgets/suppliers/
        policies/billing/departments, change the chatbot or the widget token,
        or read company-wide analytics. Each route names the capability it
        needs (default ``hr.manage``); the role matrix in auth_decorators
        decides. Returns None when allowed, otherwise a denial response (JSON
        401/403 when ``as_json`` else a flash + redirect).
        """
        base = require_hr_access()
        if base is not None:
            if as_json:
                logged_in = 'user' in session
                resp = jsonify({'success': False,
                                'message': 'Du har ikke adgang til denne handling.' if logged_in else 'Log ind for at fortsætte.'})
                resp.status_code = 403 if logged_in else 401
                return resp
            return base
        if session.get('role') == 'admin' and session.get('admin_acting_company_id'):
            return None
        if can(cap):
            return None
        if as_json:
            resp = jsonify({'success': False,
                            'message': 'Du har ikke adgang til denne handling.'})
            resp.status_code = 403
            return resp
        flash("Du har ikke adgang til denne side.", "danger")
        return redirect(url_for('hr_dashboard.dashboard'))

    def _dept_scope(company):
        """Department a *department head* is limited to, else None (no scoping).

        Company admins, HR managers and platform admins see every department.
        A department head with no department resolves to '' so they match
        nothing rather than everything (fail closed).
        """
        if department_scope() is None:  # the role matrix decides who is scoped
            return None
        return (company or {}).get('department') or ''

    def get_company_context():
        """The current user's company context, read once per GET request."""
        import request_memo

        key = ('hr_company_context', session.get('user'), session.get('admin_acting_company_id'))
        result = request_memo.memo(key, _load_company_context)
        return dict(result) if isinstance(result, dict) else result

    def _load_company_context():
        """Get current user's company context.

        Admin impersonation: when a platform admin has an
        ``admin_acting_company_id`` in session, resolve THAT company directly by
        id (the admin is not a company_users member, so the membership join would
        return None). We also align session['company_id'] to the acting company
        so the company-scoped HR tools (which read session['company_id']) operate
        on the impersonated tenant.
        """
        if 'user' not in session:
            return None

        import request_memo

        def _remember(row):
            # Branding and the feature lookup reuse this row instead of re-reading it.
            request_memo.prime_company_row(row)
            return row

        acting = session.get('admin_acting_company_id')
        if session.get('role') == 'admin' and acting:
            try:
                cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
                cur.execute("SELECT c.* FROM companies c WHERE c.id = %s", (acting,))
                row = cur.fetchone()
                cur.close()
                if row:
                    _remember(row)
                    if session.get('company_id') != row['id']:
                        session['company_id'] = row['id']
                    row['user_role'] = 'company_admin'
                    row['department'] = None
                    row['permissions'] = None
                    return row
            except Exception as e:
                current_app.logger.error(f"Error resolving acting company: {e}")
                # Fall through to the normal membership lookup.

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT c.*, cu.role as user_role, cu.department, cu.permissions
                FROM companies c
                JOIN company_users cu ON c.id = cu.company_id
                JOIN users u ON cu.user_id = u.id
                WHERE u.username = %s AND cu.status = 'active'
            """, (session['user'],))
            result = cur.fetchone()
            cur.close()
            return _remember(result)
        except Exception as e:
            current_app.logger.error(f"Error getting company context: {e}")
            return None

    @hr_dashboard_bp.route('')
    @hr_dashboard_bp.route('/')
    def dashboard():
        """Main HR Dashboard with key metrics and insights"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        # S-2.3: the company-wide overview is for HR; a department head works
        # from their own department.
        if department_scope() is not None:
            return redirect(url_for('hr_dashboard.my_department'))

        try:
            ctx = _hr_dashboard_metrics(company)
        except Exception as e:
            current_app.logger.error(f"Error loading HR dashboard: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('dashboard.dashboard'))
        # The first-run checklist is computed in the (cached) metrics; whether THIS
        # company dismissed it is read fresh, so dismissing takes effect at once.
        onboarding_dismissed = False
        try:
            mc = current_app.mysql.connection.cursor()
            mc.execute("SELECT 1 FROM schema_meta WHERE meta_key = %s", ("hr_onboarding_dismissed:%s" % company['id'],))
            onboarding_dismissed = mc.fetchone() is not None
            mc.close()
        except Exception:
            onboarding_dismissed = False
        # "Kom i gang" card: shown while a check is open, a short note after the last one
        # is met, then gone. Any failure falls back to showing the card.
        onboarding_card = None
        try:
            import customer_success
            import MySQLdb.cursors
            oc = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            try:
                onboarding_card = customer_success.onboarding_card(oc, company['id'])
                current_app.mysql.connection.commit()
            finally:
                oc.close()
        except Exception as e:
            current_app.logger.debug("onboarding card unavailable: %s", e)
            try:
                current_app.mysql.connection.rollback()
            except Exception:
                pass
        return render_template('fm/hr.html', company=company, onboarding_dismissed=onboarding_dismissed,
                               onboarding_card=onboarding_card, active_hr_page='dashboard', **ctx)

    @hr_dashboard_bp.route('/onboarding/dismiss', methods=['POST'])
    def dismiss_onboarding():
        """Hide the first-run checklist for this company (N-2.2)."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if company:
            try:
                cur = current_app.mysql.connection.cursor()
                cur.execute(
                    "INSERT INTO schema_meta (meta_key, meta_value) VALUES (%s, 'dismissed') "
                    "ON DUPLICATE KEY UPDATE meta_value = VALUES(meta_value)",
                    ("hr_onboarding_dismissed:%s" % company['id'],))
                current_app.mysql.connection.commit()
                cur.close()
            except Exception as e:
                current_app.logger.warning(f"dismiss onboarding: {e}")
        return redirect(url_for('hr_dashboard.dashboard'))

    @ttl_cache(seconds=120, key=lambda company: company['id'])
    def _hr_dashboard_metrics(company):
        """Per-company HR dashboard metrics, cached 120s per worker keyed by
        company id. The body reads only company['id'], so the result is the same
        for every user of a company; the per-user `company` object is passed
        fresh into the template by the route above and is never cached. Raises on
        error so a failed load is not cached and the route can flash + redirect."""
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Key HR Metrics
            cur.execute("""
                SELECT 
                    COUNT(DISTINCT cu.user_id) as total_employees,
                    COUNT(DISTINCT CASE WHEN cu.status = 'active' THEN cu.user_id END) as active_employees,
                    COUNT(DISTINCT CASE WHEN cu.last_login >= DATE_SUB(NOW(), INTERVAL 30 DAY) THEN cu.user_id END) as active_last_30_days,
                    COUNT(DISTINCT CASE WHEN cu.added_at >= DATE_SUB(NOW(), INTERVAL 30 DAY) THEN cu.user_id END) as new_hires_30_days,
                    COUNT(DISTINCT cu.department) as total_departments,
                    AVG(DATEDIFF(NOW(), cu.hire_date)) as avg_tenure_days
                FROM company_users cu
                WHERE cu.company_id = %s
            """, (company['id'],))
            hr_metrics = cur.fetchone()
            
            # Learning & Development Metrics
            cur.execute("""
                SELECT 
                    COUNT(DISTINCT co.id) as total_enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completed_courses,
                    COUNT(DISTINCT CASE WHEN (co.status IN ('approved', 'booked') AND COALESCE(co.completion_status, '') <> 'completed') THEN co.id END) as in_progress_courses,
                    COUNT(DISTINCT CASE WHEN co.completion_deadline < NOW() AND (NOT (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') AND co.status NOT IN ('cancelled', 'rejected')) THEN co.id END) as overdue_courses,
                    COALESCE(SUM(CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.price END), 0) as total_training_investment,
                    COUNT(DISTINCT co.user_id) as employees_with_training
                FROM course_orders co
                WHERE co.company_id = %s
            """, (company['id'],))
            learning_metrics = cur.fetchone()
            
            # Company-specific Orders
            cur.execute("""
                SELECT 
                    co.order_id, co.product_title, co.product_handle, co.price, co.status,
                    co.created_at, co.updated_at, co.user_email, co.user_name, co.user_phone,
                    co.variant_date, co.variant_location, co.completion_status,
                    u.username, cu.department, cu.job_title
                FROM course_orders co
                JOIN users u ON co.user_id = u.id
                JOIN company_users cu ON co.user_id = cu.user_id AND co.company_id = cu.company_id
                WHERE co.company_id = %s
                ORDER BY co.created_at DESC
                LIMIT 50
            """, (company['id'],))
            company_orders = cur.fetchall()
            
            # Process orders for display
            recent_orders = []
            pending_orders_count = 0
            completed_orders_count = 0
            total_revenue = 0
            
            for order in company_orders:
                if order['status'] in ('pending_approval', 'approved', 'pending'):
                    pending_orders_count += 1
                elif order['status'] == 'completed':
                    completed_orders_count += 1
                    if order['price']:
                        total_revenue += float(order['price'])
                
                recent_orders.append({
                    'order_id': order['order_id'] or 'N/A',
                    'order_id_short': order['order_id'][:8] if order['order_id'] else 'N/A',
                    'product_title': order['product_title'] or 'Unknown Course',
                    'product_handle': order.get('product_handle', ''),
                    'price': order['price'] or '0',
                    'status': order.get('status', 'unknown'),
                    'completion_status': order.get('completion_status', 'not_started'),
                    'created_at': (
                        order['created_at'].strftime('%Y-%m-%d %H:%M')
                        if order['created_at'] else 'N/A'
                    ),
                    'updated_at': (
                        order['updated_at'].strftime('%Y-%m-%d %H:%M')
                        if order.get('updated_at') else 'N/A'
                    ),
                    'user_email': order.get('user_email', 'N/A'),
                    'user_name': order.get('user_name', 'N/A'),
                    'user_phone': order.get('user_phone', 'N/A'),
                    'username': order.get('username', 'N/A'),
                    'department': order.get('department', 'N/A'),
                    'job_title': order.get('job_title', 'N/A'),
                    'variant_date': order.get('variant_date', ''),
                    'variant_location': order.get('variant_location', ''),
                    'category': 'Company Training'
                })
            
            # Company-specific Chatbot Interactions
            cur.execute("""
                SELECT 
                    COUNT(DISTINCT ci.id) as total_chatbot_interactions,
                    COUNT(DISTINCT ci.username) as employees_using_chatbot,
                    COALESCE(AVG(ci.interaction_quality_score), 0) as avg_interaction_quality,
                    COUNT(DISTINCT CASE WHEN ci.created_at >= DATE_SUB(NOW(), INTERVAL 7 DAY) THEN ci.username END) as active_users_7_days
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id AND cu.company_id = ci.company_id
                WHERE cu.company_id = %s
            """, (company['id'],))
            engagement_metrics = cur.fetchone()
            
            # Department Performance
            cur.execute("""
                SELECT 
                    cu.department,
                    COUNT(DISTINCT cu.user_id) as employee_count,
                    COUNT(DISTINCT co.id) as total_enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completed_courses,
                    ROUND(
                        COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) * 100.0 / 
                        NULLIF(COUNT(DISTINCT co.id), 0), 1
                    ) as completion_rate,
                    COUNT(DISTINCT CASE WHEN cu.last_chatbot_interaction >= DATE_SUB(NOW(), INTERVAL 30 DAY) THEN cu.user_id END) as active_chatbot_users,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress
                FROM company_users cu
                LEFT JOIN course_orders co ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                LEFT JOIN employee_learning_progress elp ON cu.user_id = elp.user_id AND cu.company_id = elp.company_id
                WHERE cu.company_id = %s AND cu.status = 'active'
                GROUP BY cu.department
                ORDER BY employee_count DESC
            """, (company['id'],))
            department_performance = cur.fetchall()
            
            # Recent Activity & Alerts
            cur.execute("""
                SELECT 
                    'course_completion' as alert_type,
                    CONCAT(u.username, ' completed ', co.product_title) as message,
                    co.completion_date as alert_time,
                    'success' as alert_level
                FROM course_orders co
                JOIN users u ON co.user_id = u.id
                WHERE co.company_id = %s AND (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') 
                AND co.completion_date >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                
                UNION ALL
                
                SELECT 
                    'overdue_course' as alert_type,
                    CONCAT(u.username, ' has overdue course: ', co.product_title) as message,
                    co.completion_deadline as alert_time,
                    'warning' as alert_level
                FROM course_orders co
                JOIN users u ON co.user_id = u.id
                WHERE co.company_id = %s AND co.completion_deadline < NOW() 
                AND (NOT (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') AND co.status NOT IN ('cancelled', 'rejected'))
                
                UNION ALL
                
                SELECT 
                    'new_hire' as alert_type,
                    CONCAT('New employee added: ', u.username, ' (', cu.department, ')') as message,
                    cu.added_at as alert_time,
                    'info' as alert_level
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                WHERE cu.company_id = %s AND cu.added_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                
                ORDER BY alert_time DESC
                LIMIT 10
            """, (company['id'], company['id'], company['id']))
            recent_alerts = cur.fetchall()
            
            # Top Performers
            cur.execute("""
                SELECT 
                    u.username, cu.department, cu.job_title,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as courses_completed,
                    COUNT(DISTINCT co.id) as courses_enrolled,
                    cu.total_chatbot_queries,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress,
                    cu.last_chatbot_interaction
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                LEFT JOIN course_orders co ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                LEFT JOIN employee_learning_progress elp ON cu.user_id = elp.user_id AND cu.company_id = elp.company_id
                WHERE cu.company_id = %s AND cu.status = 'active'
                GROUP BY cu.user_id, u.username, cu.department, cu.job_title, cu.total_chatbot_queries, cu.last_chatbot_interaction
                HAVING courses_completed > 0 OR cu.total_chatbot_queries > 0
                ORDER BY courses_completed DESC, cu.total_chatbot_queries DESC
                LIMIT 10
            """, (company['id'],))
            top_performers = cur.fetchall()
            
            # Learning Paths Progress
            cur.execute("""
                SELECT 
                    lp.path_name, lp.path_category,
                    COUNT(DISTINCT elp.user_id) as enrolled_employees,
                    COUNT(DISTINCT CASE WHEN elp.completed_at IS NOT NULL THEN elp.user_id END) as completed_employees,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress
                FROM learning_paths lp
                LEFT JOIN employee_learning_progress elp ON lp.id = elp.learning_path_id
                WHERE lp.company_id = %s AND lp.is_active = 1
                GROUP BY lp.id, lp.path_name, lp.path_category
                ORDER BY enrolled_employees DESC
                LIMIT 5
            """, (company['id'],))
            learning_paths_progress = cur.fetchall()
            
            # Phase 2.2: Pending approvals count for dashboard
            cur.execute("""
                SELECT COUNT(*) AS cnt FROM order_approvals
                WHERE company_id = %s AND status = 'pending'
            """, (company['id'],))
            pending_approvals_count = cur.fetchone()['cnt'] or 0

            # Phase 2.3: Budget summary for dashboard
            import datetime as _dt
            _fy = _dt.datetime.now().year
            cur.execute("""
                SELECT COALESCE(SUM(annual_budget), 0) AS total_budget,
                       COALESCE(SUM(spent), 0) AS total_spent
                FROM department_budgets
                WHERE company_id = %s AND fiscal_year = %s
            """, (company['id'], _fy))
            budget_summary = cur.fetchone()
            total_training_budget = float(budget_summary['total_budget'] or 0)
            total_budget_spent = float(budget_summary['total_spent'] or 0)
            budget_remaining = total_training_budget - total_budget_spent
            budget_utilization = round((total_budget_spent / total_training_budget * 100), 1) if total_training_budget > 0 else 0

            # Trending Topics (Phase 1 quick win) - what employees are searching for
            cur.execute("""
                SELECT COALESCE(ci.query_type, 'general') AS topic,
                       COUNT(*) AS cnt
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s
                  AND ci.created_at >= DATE_SUB(NOW(), INTERVAL 30 DAY)
                GROUP BY ci.query_type
                ORDER BY cnt DESC
                LIMIT 8
            """, (company['id'],))
            trending_topics = cur.fetchall()

            # Tool usage within company
            cur.execute("""
                SELECT ci.tools_used
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s
                  AND ci.tools_used IS NOT NULL AND ci.tools_used != ''
                  AND ci.created_at >= DATE_SUB(NOW(), INTERVAL 30 DAY)
            """, (company['id'],))
            _company_tool_usage = {}
            for r in cur.fetchall():
                for tool in r['tools_used'].split(','):
                    tool = tool.strip()
                    if tool:
                        _company_tool_usage[tool] = _company_tool_usage.get(tool, 0) + 1
            company_tool_usage = dict(sorted(_company_tool_usage.items(), key=lambda x: x[1], reverse=True)[:6])

            # Avg feedback for company
            cur.execute("""
                SELECT AVG(ci.feedback_rating) AS avg_fb,
                       COUNT(CASE WHEN ci.feedback_rating <> 0 THEN 1 END) AS fb_count
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s
                  AND ci.feedback_rating IS NOT NULL AND ci.feedback_rating <> 0
            """, (company['id'],))
            fb_row = cur.fetchone()
            from feedback_scale import to_five
            company_avg_feedback = to_five(fb_row['avg_fb'])
            company_feedback_count = fb_row['fb_count'] or 0

            # Phase 3.2: Recent AI insights
            cur.execute("""
                SELECT id, insight_type, title, body, severity, generated_at, is_read
                FROM company_insights
                WHERE company_id = %s AND (expires_at IS NULL OR expires_at > NOW())
                ORDER BY generated_at DESC LIMIT 6
            """, (company['id'],))
            recent_insights = cur.fetchall()

            # Phase 3.3: ROI quick metrics
            cur.execute("""
                SELECT COALESCE(SUM(price), 0) AS total_spend,
                       COUNT(DISTINCT user_id) AS trained,
                       COUNT(CASE WHEN (status = 'completed' OR COALESCE(completion_status, '') = 'completed') THEN 1 END) AS completed
                FROM course_orders
                WHERE company_id = %s AND status NOT IN ('cancelled', 'rejected')
            """, (company['id'],))
            roi_row = cur.fetchone()
            roi_total_spend = float(roi_row['total_spend'] or 0)
            roi_employees_trained = roi_row['trained'] or 0
            roi_courses_completed = roi_row['completed'] or 0
            roi_spend_per_employee = round(roi_total_spend / roi_employees_trained) if roi_employees_trained > 0 else 0

            # Phase 3.5: Conversion funnel data
            cur.execute("""
                SELECT COUNT(DISTINCT ci.session_id) AS total_sessions
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s
            """, (company['id'],))
            funnel_total_sessions = cur.fetchone()['total_sessions'] or 0

            cur.execute("""
                SELECT COUNT(DISTINCT ci.session_id) AS cnt
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s AND ci.products_shown IS NOT NULL
            """, (company['id'],))
            funnel_sessions_products = cur.fetchone()['cnt'] or 0

            cur.execute("""
                SELECT COUNT(DISTINCT co.chatbot_session_id) AS cnt
                FROM course_orders co
                WHERE co.company_id = %s AND co.chatbot_session_id IS NOT NULL AND co.chatbot_session_id != ''
            """, (company['id'],))
            funnel_sessions_orders = cur.fetchone()['cnt'] or 0

            cur.execute("""
                SELECT COUNT(*) AS cnt
                FROM course_orders
                WHERE company_id = %s AND (status = 'completed' OR COALESCE(completion_status, '') = 'completed')
            """, (company['id'],))
            funnel_completed_orders = cur.fetchone()['cnt'] or 0

            funnel = {
                'total_sessions': funnel_total_sessions,
                'sessions_with_products': funnel_sessions_products,
                'sessions_with_orders': funnel_sessions_orders,
                'completed_orders': funnel_completed_orders,
            }

            # Onboarding checklist
            has_employees = (hr_metrics.get('total_employees', 0) or 0) > 1
            try:
                cur.execute("SELECT COUNT(*) as cnt FROM company_departments WHERE company_id = %s", (company['id'],))
                has_departments = (cur.fetchone()['cnt'] or 0) > 0
            except Exception:
                has_departments = False
            has_budgets = total_training_budget > 0
            has_orders = len(recent_orders) > 0
            has_used_chatbot = (engagement_metrics.get('total_chatbot_interactions', 0) or 0) > 0
            onboarding_checks = [has_employees, has_departments, has_budgets, has_orders, has_used_chatbot]
            onboarding = {
                'has_employees': has_employees,
                'has_departments': has_departments,
                'has_budgets': has_budgets,
                'has_orders': has_orders,
                'has_used_chatbot': has_used_chatbot,
                'completed_count': sum(1 for c in onboarding_checks if c),
            }

            # Recent audit activity
            cur.execute("""
                SELECT al.action_type, al.details, al.created_at,
                       u.username as user_name
                FROM audit_log al
                LEFT JOIN users u ON al.user_id = u.id
                WHERE al.company_id = %s
                ORDER BY al.created_at DESC LIMIT 10
            """, (company['id'],))
            recent_activity = cur.fetchall()

            # Recent Chatbot Sessions for Dashboard
            cur.execute("""
                SELECT 
                    ci.session_id, ci.username, 
                    COUNT(*) as query_count, 
                    MAX(ci.created_at) as last_activity
                FROM chatbot_interactions ci
                WHERE ci.company_id = %s
                GROUP BY ci.session_id, ci.username
                ORDER BY last_activity DESC
                LIMIT 5
            """, (company['id'],))
            recent_sessions = cur.fetchall()

            # ── Skills / Kompetence summary for dashboard ──
            # Merge from both enterprise (employee_skills_matrix) and chatbot (user_skills) tables
            skills_summary = {'total_skills': 0, 'employees_with_skills': 0, 'critical_gaps': 0, 'top_skills': [], 'critical_gap_list': []}
            try:
                # CANONICAL SCALE 1-5 (matches HR matrix/targets + viz); chatbot
                # 4-label enum spread onto 1-5 so ekspert reaches the ceiling.
                level_map_sql = "CASE skill_level WHEN 'begynder' THEN 1 WHEN 'mellem' THEN 2 WHEN 'avanceret' THEN 4 WHEN 'ekspert' THEN 5 ELSE 2 END)"

                # Unified skill count: enterprise + chatbot
                cur.execute("""
                    SELECT COUNT(DISTINCT skill_name) as total_skills,
                           COUNT(DISTINCT source_user) as employees_with_skills
                    FROM (
                        SELECT skill_name, employee_id as source_user
                        FROM employee_skills_matrix WHERE company_id = %s
                        UNION ALL
                        SELECT us.skill_name, cu.user_id as source_user
                        FROM user_skills us
                        JOIN users u ON us.username = u.username
                        JOIN company_users cu ON cu.user_id = u.id AND cu.company_id = %s
                    ) combined
                """, (company['id'], company['id']))
                sk = cur.fetchone()
                skills_summary['total_skills'] = sk['total_skills'] or 0
                skills_summary['employees_with_skills'] = sk['employees_with_skills'] or 0

                # Critical gaps (from skill targets vs actual)
                cur.execute("""
                    SELECT cst.skill_name, cst.target_level,
                           ROUND(AVG(esm.current_level), 1) as avg_level,
                           cst.target_level - ROUND(AVG(esm.current_level), 1) as gap
                    FROM company_skill_targets cst
                    LEFT JOIN employee_skills_matrix esm
                        ON esm.company_id = cst.company_id AND esm.skill_name = cst.skill_name
                    WHERE cst.company_id = %s
                    GROUP BY cst.skill_name, cst.target_level
                    HAVING gap >= 2 OR avg_level IS NULL
                    ORDER BY gap DESC
                    LIMIT 5
                """, (company['id'],))
                critical_gaps = cur.fetchall()
                skills_summary['critical_gaps'] = len(critical_gaps)
                skills_summary['critical_gap_list'] = critical_gaps

                # Top skills across company (merged from both sources)
                cur.execute(f"""
                    SELECT skill_name, ROUND(AVG(level), 1) as avg_level,
                           COUNT(DISTINCT source_user) as employee_count
                    FROM (
                        SELECT skill_name, current_level as level, employee_id as source_user
                        FROM employee_skills_matrix WHERE company_id = %s
                        UNION ALL
                        SELECT us.skill_name, {level_map_sql} as level, cu.user_id as source_user
                        FROM user_skills us
                        JOIN users u ON us.username = u.username
                        JOIN company_users cu ON cu.user_id = u.id AND cu.company_id = %s
                    ) combined
                    GROUP BY skill_name
                    ORDER BY employee_count DESC, avg_level DESC
                    LIMIT 6
                """, (company['id'], company['id']))
                skills_summary['top_skills'] = cur.fetchall()
            except Exception as sk_err:
                current_app.logger.warning(f"Skills summary error: {sk_err}")

            total_employees = hr_metrics.get('total_employees', 0) or 0
            active_employees = hr_metrics.get('active_employees', 0) or 0
            skills_coverage_rate = round((skills_summary['employees_with_skills'] / total_employees) * 100, 1) if total_employees else 0
            avg_top_skill_level = 0
            if skills_summary['top_skills']:
                avg_top_skill_level = round(
                    sum(float(s.get('avg_level') or 0) for s in skills_summary['top_skills']) / len(skills_summary['top_skills']),
                    1
                )
            active_employee_rate = round((active_employees / total_employees) * 100, 1) if total_employees else 0
            dashboard_health = {
                'active_employee_rate': active_employee_rate,
                'skills_coverage_rate': skills_coverage_rate,
                'avg_top_skill_level': avg_top_skill_level,
                'critical_skill_names': [g.get('skill_name') for g in skills_summary['critical_gap_list'][:3]],
            }

            cur.close()

            # Department breakdown for the overview charts and list: k-floored on
            # head-count so a tiny department's completion can't be read off it.
            department_chart, department_anon_note = _kanon_department_rows(
                department_performance, 'employee_count')

            # Calculate additional metrics
            if total_employees > 0:
                engagement_rate = round((engagement_metrics['employees_using_chatbot'] / total_employees) * 100, 1) if engagement_metrics['employees_using_chatbot'] else 0
                training_participation_rate = round((learning_metrics['employees_with_training'] / total_employees) * 100, 1) if learning_metrics['employees_with_training'] else 0
            else:
                engagement_rate = 0
                training_participation_rate = 0
            
            if learning_metrics['total_enrollments'] > 0:
                completion_rate = round((learning_metrics['completed_courses'] / learning_metrics['total_enrollments']) * 100, 1)
            else:
                completion_rate = 0
            
            # Calculate conversion rate
            total_chatbot_queries = engagement_metrics.get('total_chatbot_interactions', 0)
            conversion_rate = 0
            if total_chatbot_queries > 0:
                conversion_rate = round((len(recent_orders) / total_chatbot_queries) * 100, 2)
            
            return dict(
                                 hr_metrics=hr_metrics,
                                 learning_metrics=learning_metrics,
                                 engagement_metrics=engagement_metrics,
                                 department_performance=department_performance,
                                 department_chart=department_chart,
                                 department_anon_note=department_anon_note,
                                 recent_alerts=recent_alerts,
                                 top_performers=top_performers,
                                 learning_paths_progress=learning_paths_progress,
                                 engagement_rate=engagement_rate,
                                 training_participation_rate=training_participation_rate,
                                 completion_rate=completion_rate,
                                 # Order-related data
                                 recent_orders=recent_orders,
                                 pending_orders_count=pending_orders_count,
                                 completed_orders_count=completed_orders_count,
                                 total_revenue=total_revenue,
                                 total_chatbot_queries=total_chatbot_queries,
                                 conversion_rate=conversion_rate,
                                 trending_topics=trending_topics,
                                 company_tool_usage=company_tool_usage,
                                 company_avg_feedback=company_avg_feedback,
                                 company_feedback_count=company_feedback_count,
                                 pending_approvals_count=pending_approvals_count,
                                 total_training_budget=total_training_budget,
                                 total_budget_spent=total_budget_spent,
                                 budget_remaining=budget_remaining,
                                 budget_utilization=budget_utilization,
                                 recent_insights=recent_insights,
                                 roi_total_spend=roi_total_spend,
                                 roi_employees_trained=roi_employees_trained,
                                 roi_courses_completed=roi_courses_completed,
                                 roi_spend_per_employee=roi_spend_per_employee,
                                 current_year=_fy,
                                 funnel=funnel,
                                 onboarding=onboarding,
                                 recent_sessions=recent_sessions,
                                 recent_activity=recent_activity,
                                 skills_summary=skills_summary,
                                 dashboard_health=dashboard_health)

        except Exception:
            # Never cache a failed load — propagate so the route flashes + redirects.
            raise

    @hr_dashboard_bp.route('/order/<order_id>/update', methods=['POST'])
    def update_company_order_status(order_id):
        """Updates the status of a company order"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check
        
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404
        
        if request.is_json:
            new_status = request.json.get('status')
        else:
            new_status = request.form.get('status')
        
        if not new_status:
            return jsonify({'success': False, 'message': 'Angiv en status'}), 400
        
        import order_lifecycle as _lc
        import order_service
        raw_status = (new_status or '').strip().lower()
        if raw_status not in _lc.ORDER_STATUSES and raw_status not in _lc.LEGACY_ALIASES:
            return jsonify({'success': False, 'message': 'Ugyldig status'}), 400

        try:
            _ctx = order_service.OrderContext.from_session(source='hr')
            _ctx.company_id = company['id']
            note = (request.json or {}).get('note') if request.is_json else request.form.get('note')
            reason = (request.json or {}).get('reason') if request.is_json else request.form.get('reason')
            target = _lc.normalize_status(raw_status)
            # Every writer goes through the ONE order service: transition rules,
            # budget charge/refund, history, emails and webhooks all live there.
            if target == _lc.COMPLETED:
                result = order_service.complete_order(_ctx, order_id, note=note)
            else:
                result = order_service.set_status(_ctx, order_id, target, note=note, reason=reason)
            if not result.get('success'):
                code = 404 if result.get('error') == 'not_found' else 400
                return jsonify({'success': False, 'message': result.get('message') or 'Kunne ikke opdatere ordren.'}), code
            current_app.logger.info(f"Company order {order_id} -> {target} by {session.get('user')} (company {company['id']})")
            return jsonify({
                'success': True,
                'message': f"Ordrestatus opdateret til {_lc.status_label(target, short=True)}.",
                'new_status': target,
                'status_label': _lc.status_label(target, short=True),
            })
        except Exception as e:
            current_app.logger.error(f"Error updating company order status: {e}")
            return jsonify({'success': False, 'message': 'Der opstod en fejl ved opdatering af ordren.'}), 500

    @hr_dashboard_bp.route('/order/<order_id>/details')
    def company_order_details(order_id):
        """View details of a specific company order"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Get order details for the company
            cur.execute("""
                SELECT 
                    co.*, 
                    u.username, u.email, cu.full_name,
                    cu.department, cu.job_title, cu.employee_id
                FROM course_orders co
                JOIN users u ON co.user_id = u.id
                JOIN company_users cu ON co.user_id = cu.user_id AND co.company_id = cu.company_id
                WHERE co.order_id = %s AND co.company_id = %s
            """, (order_id, company['id']))
            
            order = cur.fetchone()
            cur.close()
            
            if not order:
                flash("Ordren blev ikke fundet.", "danger")
                return redirect(url_for('hr_dashboard.dashboard'))
            
            import order_lifecycle as _lc
            import order_service
            _ctx = order_service.OrderContext.from_session(source='hr')
            _ctx.company_id = company['id']
            history = order_service.get_history(_ctx, order_id)
            import order_fulfillment
            _booking = order_fulfillment.booking_for(order_id)
            from fulfillment_routes import order_sections
            _sections = order_sections(_ctx, order, post_url=url_for('fulfillment.order_action', order_id=order_id))
            _status = _lc.normalize_status(order.get('status'))
            _bill = _lc.normalize_billing(order.get('billing_status'))
            return render_template('fm/order_details.html',
                                   order=order,
                                   assignment=order_service.assignment_info(order),
                                   booking=_booking,
                                   company=company,
                                   history=history,
                                   status=_status,
                                   status_label=_lc.status_label(_status),
                                   status_tone=_lc.STATUS_TONES[_status],
                                   status_labels=_lc.STATUS_LABELS_SHORT,
                                   billing=_bill,
                                   billing_label=_lc.billing_label(_bill),
                                   billing_tone=_lc.BILLING_TONES[_bill],
                                   billing_transitions=sorted(_lc.BILLING_TRANSITIONS[_bill]),
                                   billing_labels=_lc.BILLING_LABELS,
                                   # Same capabilities as update_billing / update_company_order_status.
                                   can_bill=can('company.billing'),
                                   can_manage=can('hr.manage'),
                                   # Booking, completion and cancelling a booked order only go through the
                                   # guarded sections (book form, verify, change request).
                                   next_statuses=[s for s in _lc.allowed_targets(_status, actors={'manager'})
                                                  if s in (_lc.APPROVED, _lc.REJECTED)
                                                  or (s == _lc.CANCELLED and _status != _lc.BOOKED)],
                                   sections=_sections)

        except Exception as e:
            current_app.logger.error(f"Error loading company order details: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    # ── Phase 2.2: Approval Workflow ──

    @hr_dashboard_bp.route('/approvals')
    def pending_approvals():
        """View pending order approvals for this company"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT oa.*, co.product_title, co.price, co.product_handle, co.status AS order_status,
                       co.variant_date, co.variant_location, co.user_email, co.user_name,
                       cod.booking_json,
                       u.username AS requester_username,
                       cu.department, cu.job_title
                FROM order_approvals oa
                JOIN course_orders co ON oa.order_id = co.order_id
                LEFT JOIN course_order_details cod ON cod.order_id = co.order_id
                JOIN users u ON oa.requester_user_id = u.id
                LEFT JOIN company_users cu ON oa.requester_user_id = cu.user_id AND oa.company_id = cu.company_id
                WHERE oa.company_id = %s
                  AND (%s IS NULL OR cu.department = %s)
                ORDER BY
                    CASE oa.status WHEN 'pending' THEN 0 ELSE 1 END,
                    oa.requested_at DESC
                LIMIT 50
            """, (company['id'], _dept_scope(company), _dept_scope(company)))
            approvals = cur.fetchall()

            # N-4.7: remaining department budget next to every request.
            budgets = {}
            try:
                cur.execute("""
                    SELECT department, annual_budget, spent FROM department_budgets
                    WHERE company_id = %s AND fiscal_year = %s
                """, (company['id'], date.today().year))
                for b in cur.fetchall():
                    budgets[b['department']] = float(b['annual_budget'] or 0) - float(b['spent'] or 0)
            except Exception:
                budgets = {}
            import order_timing
            for a in approvals:
                # The course date HR is approving: booked start, else the ordered session; never blank
                # without saying so ("Dato aftales"), and flagged when it is close.
                a['course_date'] = order_timing.course_label(a, with_time=False)
                a['starts_soon'] = None
                _start = order_timing.course_start(a)
                if _start is not None and a.get('status') == 'pending':
                    _days = (_start.date() - order_timing.now().date()).days
                    if 0 <= _days <= 14:
                        a['starts_soon'] = ('Starter i dag' if _days == 0 else 'Starter i morgen' if _days == 1
                                            else 'Starter om %d dage' % _days)
                rem = budgets.get(a.get('department'))
                a['dept_remaining'] = rem
                a['over_budget'] = bool(rem is not None and float(a.get('price') or 0) > rem)

            pending_count = sum(1 for a in approvals if a['status'] == 'pending')

            # 30-day daily approval-activity trend by status (read-only, company-scoped).
            # Activity date = COALESCE(decided_at, requested_at): decided rows
            # (approved/rejected) land on their decision day, pending rows on their
            # request day (decided_at is NULL until a decision is made). Bucketing is
            # done in SQL via GROUP BY DATE; empty days are back-filled in Python from
            # a fixed 30-day calendar so the line is continuous. Degrades to empty
            # arrays on any error so the page never breaks.
            approval_trend = {'labels': [], 'pending': [], 'approved': [], 'rejected': []}
            try:
                cur.execute("""
                    SELECT DATE(COALESCE(oa.decided_at, oa.requested_at)) AS d,
                           SUM(oa.status = 'pending')  AS pending,
                           SUM(oa.status = 'approved') AS approved,
                           SUM(oa.status = 'rejected') AS rejected
                    FROM order_approvals oa
                    WHERE oa.company_id = %s
                      AND COALESCE(oa.decided_at, oa.requested_at) >= DATE_SUB(CURDATE(), INTERVAL 29 DAY)
                    GROUP BY DATE(COALESCE(oa.decided_at, oa.requested_at))
                """, (company['id'],))
                by_day = {}
                for r in cur.fetchall():
                    if r['d'] is not None:
                        by_day[r['d']] = r
                today = date.today()
                for i in range(29, -1, -1):
                    day = today - timedelta(days=i)
                    row = by_day.get(day)
                    approval_trend['labels'].append(day.isoformat())  # chart formats via xFormat
                    approval_trend['pending'].append(int(row['pending']) if row and row['pending'] else 0)
                    approval_trend['approved'].append(int(row['approved']) if row and row['approved'] else 0)
                    approval_trend['rejected'].append(int(row['rejected']) if row and row['rejected'] else 0)
            except Exception as trend_err:
                current_app.logger.warning(f"Approval trend error: {trend_err}")
                approval_trend = {'labels': [], 'pending': [], 'approved': [], 'rejected': []}

            import order_fulfillment
            from capabilities import can
            scope = _dept_scope(company)
            tasks = []
            try:
                cur.execute("""
                    SELECT co.order_id, co.product_title, co.variant_date, co.status,
                           COALESCE(cu.full_name, co.user_name, co.username) AS participant
                    FROM course_orders co
                    JOIN company_users cu ON cu.company_id=co.company_id AND cu.user_id=co.user_id
                    WHERE co.company_id=%s AND (%s IS NULL OR cu.department=%s)
                      AND (co.status IN ('approved','pending','booked','confirmed','processing') OR
                          (co.status='completed' AND EXISTS (SELECT 1 FROM learning_outcome_reviews r
                           WHERE r.order_id=co.order_id AND r.status<>'completed')))
                    ORDER BY co.created_at
                """, (company['id'], scope, scope))
                rows = cur.fetchall() or []
                cases = order_fulfillment.case_states(cur, rows)
                actions = {'change': ('Svar på ændring', 'aendring'), 'customer_change': ('Svar på ændring', 'aendring'),
                           'booker': ('Bekræft plads', 'booking'), 'verifier': ('Bekræft deltagelse', 'deltagelse')}
                if can('company.employees'):
                    actions['outcome'] = ('Vurdér udbytte', 'udbytte')
                for row in rows:
                    case = cases[row['order_id']]
                    if case['stage'] in actions:
                        label, anchor = actions[case['stage']]
                        tasks.append(dict(row, label=label, anchor=anchor, case=case))
            except Exception:
                current_app.logger.exception("Could not load order tasks")
                tasks = None
            finally:
                cur.close()

            return render_template('fm/approvals.html',
                                   tasks=tasks,
                                   company=company,
                                   approvals=approvals,
                                   pending_count=pending_count,
                                   approval_trend=approval_trend)
        except Exception as e:
            current_app.logger.error(f"Error loading approvals: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/approvals/bulk', methods=['POST'])
    def bulk_decide_approvals():
        """Approve or reject many requests at once (N-4.7). One result per request."""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({'success': False, 'message': 'Ikke logget ind.'}), 401
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet.'}), 404
        data = request.get_json(silent=True) or {}
        decision = data.get('decision')
        ids = data.get('approval_ids') or []
        if decision not in ('approved', 'rejected') or not ids or len(ids) > 100:
            return jsonify({'success': False, 'message': 'Vælg 1-100 anmodninger og en beslutning.'}), 400
        import order_service
        ctx = order_service.OrderContext.from_session(source='hr')
        ctx.company_id = company['id']
        res = order_service.bulk_decide(ctx, ids, decision, data.get('notes') or '',
                                        department_scope=_dept_scope(company))
        word = 'godkendt' if decision == 'approved' else 'afvist'
        msg = f"{res['done']} anmodninger {word}"
        if res['failed']:
            msg += f", {res['failed']} kunne ikke behandles"
        return jsonify({'success': res['done'] > 0, 'message': msg, 'done': res['done'],
                        'failed': res['failed']})

    @hr_dashboard_bp.route('/approval/<int:approval_id>/decide', methods=['POST'])
    def decide_approval(approval_id):
        """Approve or reject an order"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({'success': False, 'message': 'Ikke logget ind'}), 401
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404

        data = request.get_json() if request.is_json else request.form
        decision = data.get('decision')  # 'approved' or 'rejected'
        notes = data.get('notes', '')

        if decision not in ('approved', 'rejected'):
            return jsonify({'success': False, 'message': 'Ugyldig beslutning'}), 400

        try:
            import order_service
            ctx = order_service.OrderContext.from_session(source='hr')
            ctx.company_id = company['id']
            # ONE transaction: approval row + order status + budget charge/refund
            # (before, the approval committed even when the status change failed and
            # an approved order ended up as "Afventer betaling" with no email).
            # S-1.6: a department head may only decide their OWN department's requests.
            result = order_service.decide_approval(ctx, approval_id, decision, notes,
                                                   department_scope=_dept_scope(company))
            if not result.get('success'):
                code = {'not_found': 404, 'forbidden': 403}.get(result.get('error'), 400)
                return jsonify({'success': False, 'message': result.get('message') or 'Kunne ikke behandle godkendelsen.'}), code
            oid = result.get('order_id') or ''
            return jsonify({
                'success': True,
                'message': f'Ordre {oid[:8]} er {"godkendt" if decision == "approved" else "afvist"}.',
                'decision': decision,
                'new_status': result.get('status'),
            })
        except Exception as e:
            current_app.logger.error(f"Error processing approval: {e}")
            return jsonify({'success': False, 'message': 'Der opstod en fejl ved behandling af godkendelsen.'}), 500

    # ── Phase 2.3: Department Budget Management ──

    @hr_dashboard_bp.route('/budgets')
    def department_budgets():
        """View and manage department training budgets"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        try:
            import datetime as _dt
            fiscal_year = int(request.args.get('year', _dt.datetime.now().year))
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # S-2.3: a department head sees (read-only) their OWN department's budget.
            _scope = _dept_scope(company)
            cur.execute("""
                SELECT db.*,
                       (SELECT COUNT(DISTINCT cu.user_id) FROM company_users cu
                        WHERE cu.company_id = db.company_id AND cu.department = db.department AND cu.status = 'active') AS employee_count
                FROM department_budgets db
                WHERE db.company_id = %s AND db.fiscal_year = %s
                  AND (%s IS NULL OR db.department = %s)
                ORDER BY db.department
            """, (company['id'], fiscal_year, _scope, _scope))
            budgets = cur.fetchall()

            # Calculate totals
            total_budget = sum(float(b['annual_budget'] or 0) for b in budgets)
            total_spent = sum(float(b['spent'] or 0) for b in budgets)

            # Get all departments that don't have budgets yet
            cur.execute("""
                SELECT DISTINCT department FROM company_users
                WHERE company_id = %s AND status = 'active' AND department IS NOT NULL
                AND department NOT IN (
                    SELECT department FROM department_budgets
                    WHERE company_id = %s AND fiscal_year = %s
                )
                AND (%s IS NULL OR department = %s)
            """, (company['id'], company['id'], fiscal_year, _scope, _scope))
            unbudgeted_depts = [r['department'] for r in cur.fetchall()]

            cur.close()

            return render_template('fm/budgets.html',
                                   company=company,
                                   budgets=budgets,
                                   fiscal_year=fiscal_year,
                                   total_budget=total_budget,
                                   total_spent=total_spent,
                                   unbudgeted_depts=unbudgeted_depts)
        except Exception as e:
            current_app.logger.error(f"Error loading budgets: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/budgets/save', methods=['POST'])
    def save_budget():
        """Create or update a department budget"""
        auth_check = require_hr_manager_access(as_json=True, cap='hr.budget.edit')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404

        data = request.get_json() if request.is_json else request.form
        department = (data.get('department') or '').strip()
        import datetime as _dt
        try:
            annual_budget = float(data.get('annual_budget', 0))
            fiscal_year = int(data.get('fiscal_year', _dt.datetime.now().year))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Ugyldige data'}), 400

        if not department or not (0 <= annual_budget < 1e12):
            return jsonify({'success': False, 'message': 'Ugyldige data'}), 400

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                INSERT INTO department_budgets (company_id, department, annual_budget, spent, fiscal_year)
                VALUES (%s, %s, %s, 0, %s)
                ON DUPLICATE KEY UPDATE annual_budget = %s
            """, (company['id'], department, annual_budget, fiscal_year, annual_budget))
            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({'success': True, 'message': f'Budget for {department} gemt.'})
        except Exception as e:
            current_app.logger.error(f"Error saving budget: {e}")
            return jsonify({'success': False, 'message': 'Budgettet kunne ikke gemmes. Prøv igen om lidt.'}), 500

    # ── Phase 3: Smart Analytics Routes ──

    @hr_dashboard_bp.route('/generate-insights', methods=['POST'])
    def generate_insights():
        """Generate AI insights for the company (on-demand)"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return jsonify({'success': False, 'message': 'Ikke logget ind'}), 401
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404
        try:
            from insights_engine import generate_company_insights
            insights = generate_company_insights(current_app._get_current_object(), company['id'])
            return jsonify({'success': True, 'count': len(insights), 'insights': [
                {'title': i['title'], 'body': i['body'], 'severity': i['severity']} for i in insights
            ]})
        except Exception as e:
            current_app.logger.error(f"Insight generation error: {e}")
            return jsonify({'success': False, 'message': str(e)}), 500

    @hr_dashboard_bp.route('/skill-gaps')
    def skill_gaps_view():
        """View skill gap heatmap"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        try:
            from insights_engine import get_skill_gap_analysis, get_skill_growth_trend
            heatmap = get_skill_gap_analysis(current_app._get_current_object(), company['id'])
            # The engine stores the k-anonymity note under a '_anon_note' key
            # next to the department buckets; lift it out so the loops below
            # (and the template) only ever see {department: {skill: data}}.
            heatmap_anon_note = None
            if isinstance(heatmap, dict):
                heatmap_anon_note = heatmap.pop('_anon_note', None)

            # Skill-uplift loop (plan #19): company-wide monthly average measured
            # skill level over time — direct evidence the level moved, not just
            # spend. Aggregate + k-anon-safe (months below k distinct employees
            # are suppressed). Guarded so a reporting failure never breaks the
            # page; the chart simply renders its empty state.
            growth_trend = {'labels': [], 'avg_levels': [], 'has_data': False}
            try:
                growth_trend = get_skill_growth_trend(
                    current_app._get_current_object(), company['id'], months=12)
            except Exception as _e:
                current_app.logger.warning(f"get_skill_growth_trend failed: {_e}")

            # Get skill targets for management
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT * FROM company_skill_targets WHERE company_id = %s ORDER BY department, skill_name
            """, (company['id'],))
            targets = cur.fetchall()

            # Get departments
            cur.execute("""
                SELECT DISTINCT department FROM company_users
                WHERE company_id = %s AND status = 'active' AND department IS NOT NULL
            """, (company['id'],))
            departments = [r['department'] for r in cur.fetchall()]
            cur.execute("""
                SELECT COUNT(DISTINCT user_id) AS cnt FROM company_users
                WHERE company_id = %s AND status = 'active'
            """, (company['id'],))
            total_active_employees = (cur.fetchone() or {}).get('cnt') or 0
            cur.close()

            # Get all employee skills for search/browse (merge enterprise + chatbot)
            # CANONICAL SCALE 1-5 (matches HR matrix/targets + viz); chatbot
            # 4-label enum spread onto 1-5 so ekspert reaches the ceiling.
            level_map = "COALESCE(us.numeric_level, CASE us.skill_level WHEN 'begynder' THEN 1 WHEN 'mellem' THEN 2 WHEN 'avanceret' THEN 4 WHEN 'ekspert' THEN 5 ELSE 2 END)"
            cur2 = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur2.execute(f"""
                SELECT skill_name, current_level, username, department, job_title, user_id, is_manager
                FROM (
                    SELECT esm.skill_name, esm.current_level,
                           u.username, cu.department, cu.job_title, cu.user_id, 1 AS is_manager
                    FROM employee_skills_matrix esm
                    JOIN company_users cu ON esm.employee_id = cu.user_id AND esm.company_id = cu.company_id
                    JOIN users u ON cu.user_id = u.id
                    WHERE esm.company_id = %s AND cu.status = 'active'
                    UNION ALL
                    SELECT us.skill_name, {level_map} as current_level,
                           u2.username, cu2.department, cu2.job_title, cu2.user_id, 0 AS is_manager
                    FROM user_skills us
                    JOIN users u2 ON us.username = u2.username
                    JOIN company_users cu2 ON cu2.user_id = u2.id AND cu2.company_id = %s AND cu2.status = 'active'
                    WHERE NOT EXISTS (
                        SELECT 1 FROM employee_skills_matrix esm2
                        WHERE esm2.employee_id = cu2.user_id
                          AND esm2.company_id = %s
                          AND esm2.skill_name = us.skill_name
                    )
                ) combined
                ORDER BY skill_name, username
            """, (company['id'], company['id'], company['id']))
            all_employee_skills = cur2.fetchall()

            # Build summary: unique skills with avg level and employee count
            from competency import canonical_skill, skill_key
            skill_summary = {}
            seen_employee_skills = set()
            for row in sorted(all_employee_skills, key=lambda r: not r.get('is_manager', True)):
                sn = canonical_skill(row['skill_name'])
                key = (row['user_id'], skill_key(sn))
                if key in seen_employee_skills or not sn:
                    continue
                seen_employee_skills.add(key)
                if sn not in skill_summary:
                    skill_summary[sn] = {'skill_name': sn, 'total_level': 0, 'count': 0, 'employees': []}
                try:
                    lvl = int(row['current_level'] or 0)
                except (ValueError, TypeError):
                    continue
                if not 1 <= lvl <= 5:
                    continue

                skill_summary[sn]['total_level'] += lvl
                skill_summary[sn]['count'] += 1
                skill_summary[sn]['employees'].append({
                    'username': row['username'],
                    'department': row['department'],
                    'job_title': row['job_title'],
                    'current_level': lvl,
                    'user_id': row['user_id']
                })
            for s in skill_summary.values():
                s['avg_level'] = round(s['total_level'] / s['count'], 1) if s['count'] else 0
            skill_list = sorted(skill_summary.values(), key=lambda x: x['skill_name'])

            # Gap summary stats
            total_gaps = 0
            critical_gaps = 0
            met_targets = 0
            moderate_gaps = 0
            if heatmap:
                for dept_skills in heatmap.values():
                    for data in dept_skills.values():
                        total_gaps += 1
                        if data.get('status') == 'red':
                            critical_gaps += 1
                        elif data.get('status') == 'yellow':
                            moderate_gaps += 1
                        elif data.get('status') == 'green':
                            met_targets += 1

            cur2.close()

            # Collect all known skill names for autocomplete
            all_skill_names = sorted(set(
                [s['skill_name'] for s in skill_list] +
                [t['skill_name'] for t in targets]
            ))

            employees_with_skills = {
                emp['user_id']
                for skill in skill_list
                for emp in skill.get('employees', [])
                if emp.get('user_id')
            }
            avg_skill_level = round(
                sum(float(s.get('avg_level') or 0) for s in skill_list) / len(skill_list),
                1
            ) if skill_list else 0
            priority_counts = {'high': 0, 'medium': 0, 'low': 0}
            for t in targets:
                priority = t.get('priority') or 'medium'
                if priority in priority_counts:
                    priority_counts[priority] += 1
            skill_dashboard = {
                'employees_with_skills': len(employees_with_skills),
                'total_active_employees': total_active_employees,
                'skill_assignments': sum(s.get('count', 0) for s in skill_list),
                'avg_skill_level': avg_skill_level,
                'coverage_rate': round((len(employees_with_skills) / total_active_employees) * 100, 1) if total_active_employees else 0,
                'moderate_gaps': moderate_gaps,
                'priority_counts': priority_counts,
            }

            return render_template('fm/skill_gaps.html',
                                   company=company, heatmap=heatmap or {},
                                   targets=targets, departments=departments,
                                   skill_list=skill_list,
                                   all_employee_skills=all_employee_skills,
                                   all_skill_names=all_skill_names,
                                   skill_dashboard=skill_dashboard,
                                   growth_trend=growth_trend,
                                   heatmap_anon_note=heatmap_anon_note,
                                   total_gaps=total_gaps,
                                   critical_gaps=critical_gaps,
                                   met_targets=met_targets,
                                   active_hr_page='skill_gaps')
        except Exception as e:
            current_app.logger.error(f"Skill gaps error: {e}")
            flash("Fejl ved indlæsning af kompetencedata.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/skill-targets/save', methods=['POST'])
    def save_skill_target():
        """Add or update a skill target"""
        auth_check = require_hr_manager_access(cap='hr.manage')
        if auth_check:
            return jsonify({'success': False, 'message': 'Du har ikke adgang til at ændre kompetencemål.'}), 401
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet.'}), 404
        data = request.get_json() if request.is_json else request.form
        dept = (data.get('department') or '').strip()
        skill = (data.get('skill_name') or '').strip()
        try:
            target = max(1, min(5, int(data.get('target_level', 3))))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Målniveau skal være et tal mellem 1 og 5.'}), 400
        priority = data.get('priority', 'medium')
        if priority not in ('low', 'medium', 'high'):
            priority = 'medium'
        if not skill:
            return jsonify({'success': False, 'message': 'Angiv et kompetencenavn'}), 400
        try:
            cur = current_app.mysql.connection.cursor()
            updated = 0
            if not dept:
                # "Alle afdelinger" is stored as NULL, and MySQL never treats NULLs
                # as equal in the unique key, so ON DUPLICATE KEY cannot dedupe it:
                # update the existing company-wide target explicitly.
                cur.execute("""
                    UPDATE company_skill_targets SET target_level = %s, priority = %s
                    WHERE company_id = %s AND department IS NULL AND skill_name = %s
                """, (target, priority, company['id'], skill))
                updated = cur.rowcount or 0
            if not updated:
                cur.execute("""
                    INSERT INTO company_skill_targets (company_id, department, skill_name, target_level, priority)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE target_level = %s, priority = %s
                """, (company['id'], dept or None, skill, target, priority, target, priority))
            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({'success': True, 'message': f'Kompetencemål for "{skill}" gemt.'})
        except Exception as e:
            current_app.logger.error(f"save_skill_target error: {e}")
            return jsonify({'success': False, 'message': 'Målet kunne ikke gemmes. Prøv igen om lidt.'}), 500

    @hr_dashboard_bp.route('/skill-targets/<int:target_id>/delete', methods=['POST'])
    def delete_skill_target(target_id):
        """Delete a skill target"""
        auth_check = require_hr_manager_access(cap='hr.manage')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('hr_dashboard.skill_gaps_view'))
        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("DELETE FROM company_skill_targets WHERE id = %s AND company_id = %s",
                        (target_id, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Kompetencemål slettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Error deleting skill target: {e}")
            flash("Fejl ved sletning.", "danger")
        return redirect(url_for('hr_dashboard.skill_gaps_view'))

    @hr_dashboard_bp.route('/skills/assign', methods=['POST'])
    def assign_employee_skill():
        """Assign or update a skill for one or more employees"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({'success': False, 'message': 'Du har ikke adgang til denne handling.'}), 401
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet.'}), 404
        data = request.get_json() if request.is_json else {}
        skill_name = (data.get('skill_name') or '').strip()
        try:
            level = max(1, min(5, int(data.get('level', 2))))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Niveau skal være et tal mellem 1 og 5.'}), 400
        employee_ids = data.get('employee_ids', [])
        department = (data.get('department') or '').strip()

        if not skill_name:
            return jsonify({'success': False, 'message': 'Kompetencenavn påkrævet'}), 400

        try:
            cur = current_app.mysql.connection.cursor()
            # If department specified, assign to all active employees in that department
            if department and not employee_ids:
                cur.execute("""
                    SELECT user_id FROM company_users
                    WHERE company_id = %s AND department = %s AND status = 'active'
                """, (company['id'], department))
                # The app-wide cursor class is DictCursor, so rows are dicts.
                employee_ids = [(r['user_id'] if isinstance(r, dict) else r[0]) for r in cur.fetchall()]

            if not employee_ids:
                return jsonify({'success': False, 'message': 'Ingen medarbejdere valgt'}), 400

            import skill_history as _sh
            count = 0
            for eid in employee_ids:
                # Capture the pre-change level so the history trail records a real
                # before/after trajectory point (plan #19), then overwrite.
                prev_level = _sh.set_matrix_level(cur, company['id'], eid, skill_name, level)
                # Append-only skill-history snapshot in the SAME transaction.
                # Guarded: a history-append failure never aborts the real write.
                recorded = _sh.record_snapshot(
                    cur, company['id'], eid, skill_name, level,
                    previous_level=prev_level, source='assign')
                if not recorded and prev_level != level:
                    raise ValueError('Kompetencehistorikken kunne ikke gemmes.')
                count += 1

            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({'success': True, 'message': f'Kompetence tildelt {count} medarbejder(e).'})
        except Exception as e:
            current_app.mysql.connection.rollback()
            current_app.logger.error(f"assign_employee_skill error: {e}")
            return jsonify({'success': False, 'message': 'Kompetencen kunne ikke tildeles. Prøv igen om lidt.'}), 500

    @hr_dashboard_bp.route('/skills/confirm-uplift', methods=['POST'])
    def confirm_skill_uplift():
        """Confirm a post-training skill level for ONE employee+skill (plan #19).

        The genuinely net-new capture path that closes the skill-uplift loop:
        after an employee completes a course, a manager confirms the new
        ``current_level`` here. This (a) updates ``employee_skills_matrix`` and
        (b) appends a ``source='post_course'`` row to ``employee_skill_history``
        linked (optionally) to the ``course_orders`` row that drove the lift, so
        gap closure becomes measured evidence rather than inferred from spend.

        Manager-scoped: writing one named employee's skill level is people-level,
        so it requires a company manager (company_admin / hr_manager) — the same
        bar the advisor write tools and skill-target writes use. Strictly
        company-scoped: the employee must belong to the session company.
        """
        # Base HR auth (also handles unauthenticated + admin impersonation).
        if require_hr_access():
            return jsonify({'success': False, 'message': 'Ingen adgang.'}), 401
        # Narrow to a company manager: confirming a NAMED employee's level is
        # people-level, so department_head (allowed for the read pages) is not
        # enough. The role matrix decides (platform admins hold everything).
        if not can('company.employees'):
            return jsonify({'success': False, 'message': 'Kun virksomhedsadministrator eller HR-leder kan bekræfte kompetenceløft.'}), 403

        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomhed ikke fundet.'}), 404

        data = request.get_json() if request.is_json else {}
        skill_name = (data.get('skill_name') or '').strip()
        if not skill_name:
            return jsonify({'success': False, 'message': 'Kompetencenavn påkrævet.'}), 400
        skill_name = skill_name[:100]
        try:
            employee_id = int(data.get('employee_id'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Vælg en medarbejder.'}), 400
        try:
            new_level = int(data.get('level'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Angiv et nyt niveau (1-5).'}), 400
        if not (1 <= new_level <= 5):
            return jsonify({'success': False, 'message': 'Niveau skal være mellem 1 og 5.'}), 400
        order_id = data.get('order_id')

        try:
            cur = current_app.mysql.connection.cursor()
            # Company-scope guard: the employee must be an active member of THIS
            # company — never let a manager rate someone in another tenant.
            cur.execute("""
                SELECT 1 FROM company_users
                WHERE company_id = %s AND user_id = %s AND status = 'active'
            """, (company['id'], employee_id))
            if not cur.fetchone():
                cur.close()
                return jsonify({'success': False, 'message': 'Medarbejder ikke fundet i din virksomhed.'}), 404

            # If an order_id is supplied, verify it belongs to THIS company so the
            # history row can never link to a foreign tenant's order.
            linked_order = None
            if order_id is not None:
                try:
                    oid = int(order_id)
                    cur.execute("""
                        SELECT 1 FROM course_orders WHERE id = %s AND company_id = %s
                    """, (oid, company['id']))
                    if cur.fetchone():
                        linked_order = oid
                except (TypeError, ValueError):
                    linked_order = None

            import skill_history as _sh
            prev_level = _sh.set_matrix_level(cur, company['id'], employee_id, skill_name, new_level)
            recorded = _sh.record_snapshot(
                cur, company['id'], employee_id, skill_name, new_level,
                previous_level=prev_level, source='post_course', order_id=linked_order)
            if not recorded and prev_level != new_level:
                raise ValueError('Kompetencehistorikken kunne ikke gemmes.')
            current_app.mysql.connection.commit()
            cur.close()

            if prev_level is None:
                msg = f"Niveau registreret for '{skill_name}' ({new_level}/5)."
            elif new_level > prev_level:
                msg = f"Kompetenceløft bekræftet: '{skill_name}' {prev_level} → {new_level} (af 5)."
            elif new_level == prev_level:
                msg = f"Niveau uændret for '{skill_name}' ({new_level}/5)."
            else:
                msg = f"Niveau opdateret for '{skill_name}': {prev_level} → {new_level} (af 5)."
            return jsonify({'success': True, 'message': msg,
                            'previous_level': prev_level, 'level': new_level,
                            'recorded': recorded})
        except Exception as e:
            current_app.logger.error(f"confirm_skill_uplift error: {e}")
            try:
                current_app.mysql.connection.rollback()
            except Exception:
                pass
            return jsonify({'success': False, 'message': 'Fejl ved registrering af kompetenceløft.'}), 500

    @hr_dashboard_bp.route('/roi')
    def roi_dashboard():
        """Training ROI dashboard"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        try:
            import datetime as _dt
            try:
                fiscal_year = int(request.args.get('year', _dt.datetime.now().year))
            except (TypeError, ValueError):
                fiscal_year = _dt.datetime.now().year
            from insights_engine import get_roi_metrics, get_predictive_data, get_uplift_roi
            # Canonical ROI engine — single source of truth, real headline data.
            roi = get_roi_metrics(current_app._get_current_object(), company['id'], fiscal_year)
            predictions = get_predictive_data(current_app._get_current_object(), company['id'])
            # Search terms are verbatim employee wording: keep only terms searched
            # at least k times (same floor as aggregate_workforce_risk) so one
            # person's exact query never shows up on the chart. Fail closed.
            trend_anon_note = None
            if isinstance(predictions, dict) and predictions.get('trending_courses'):
                raw_terms = list(predictions.get('trending_courses') or [])
                safe_terms = [t for t in raw_terms if isinstance(t, dict) and _kanon is not None
                              and _kanon.is_cohort_safe(t.get('cnt'))]
                if len(safe_terms) < len(raw_terms):
                    trend_anon_note = (_kanon.anon_note() if _kanon is not None
                                       else 'Sjældne søgninger er skjult af hensyn til anonymitet')
                predictions = dict(predictions, trending_courses=safe_terms)

            # Skill-uplift loop (plan #19): MEASURED aggregate skill lift vs
            # spend for the year — upgrades ROI from cost/throughput to measured
            # outcome. Aggregate + k-anon-safe (suppresses below k distinct
            # employees). Guarded so a reporting failure renders a clean empty
            # state instead of breaking the ROI page.
            uplift = None
            try:
                uplift = get_uplift_roi(current_app._get_current_object(), company['id'], fiscal_year)
            except Exception as _e:
                current_app.logger.warning(f"get_uplift_roi (HR) failed: {_e}")
                uplift = None

            # AI-attributed revenue — the renewal-justifying "AI-rådgiveren drev
            # X kr" headline. Tenant-scoped (never None) with the small-tenant
            # suppression floor ON: for a tiny tenant a single attributed order's
            # value is re-identifiable, so report_query zeroes it + sets a note.
            # Guarded so a reporting failure renders a clean empty state instead
            # of breaking the whole ROI page.
            ai_revenue = None
            try:
                import report_query as _rq
                ai_revenue = _rq.attributed_revenue(
                    company['id'], 90, suppress_floor=True)
            except Exception as _e:
                current_app.logger.warning(f"attributed_revenue (HR) failed: {_e}")
                ai_revenue = None

            # Monthly spend for the fiscal year (company-wide total, same filter
            # as the ROI headline) so the page shows WHEN the money went out,
            # not just how much. Future months of the current year are omitted.
            monthly_spend = {'labels': [], 'spend': []}
            try:
                mcur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
                mcur.execute("""
                    SELECT MONTH(created_at) AS m, COALESCE(SUM(price), 0) AS spend
                    FROM course_orders
                    WHERE company_id = %s
                      AND status NOT IN ('cancelled', 'rejected')
                      AND YEAR(created_at) = %s
                    GROUP BY MONTH(created_at)
                """, (company['id'], fiscal_year))
                by_month = {int(r['m']): float(r['spend'] or 0) for r in (mcur.fetchall() or []) if r.get('m')}
                mcur.close()
                now = _dt.datetime.now()
                last_month = 12 if fiscal_year < now.year else (now.month if fiscal_year == now.year else 0)
                month_names = ['jan', 'feb', 'mar', 'apr', 'maj', 'jun', 'jul', 'aug', 'sep', 'okt', 'nov', 'dec']
                for m in range(1, last_month + 1):
                    monthly_spend['labels'].append(month_names[m - 1])
                    monthly_spend['spend'].append(round(by_month.get(m, 0)))
            except Exception as _e:
                current_app.logger.warning(f"ROI monthly spend failed: {_e}")
                monthly_spend = {'labels': [], 'spend': []}

            return render_template('fm/roi.html',
                                   company=company, roi=roi, predictions=predictions,
                                   ai_revenue=ai_revenue, uplift=uplift,
                                   monthly_spend=monthly_spend,
                                   trend_anon_note=trend_anon_note,
                                   fiscal_year=fiscal_year)
        except Exception as e:
            current_app.logger.error(f"ROI dashboard error: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/funnel')
    def funnel_dashboard():
        """HR-scoped conversion funnel (chatbot session -> order).

        Surfaces report_query.conversion_funnel for the CURRENT company only
        (never None / platform-wide). The suppression floor is ON: a tenant with
        fewer than k distinct sessions would re-identify a single learner's
        journey, so the query zeroes every stage and returns an anon_note that
        the template renders as a privacy notice instead of the funnel.
        """
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            days = int(request.args.get('days', 30))
        except (TypeError, ValueError):
            days = 30
        if days not in (7, 30, 90, 180, 365):
            days = 30

        funnel = {
            'sessions': 0, 'searches': 0, 'shown': 0, 'ordered': 0,
            'rate_search': 0.0, 'rate_shown': 0.0, 'rate_ordered': 0.0,
            'overall_rate': 0.0, 'days': days, 'company_id': company['id'],
            'suppressed': False, 'anon_note': None,
        }
        daily = {'labels': [], 'data': []}
        try:
            import report_query as _rq
            # Company-scoped (never None) with the small-tenant floor ON.
            funnel = _rq.conversion_funnel(company['id'], days, suppress_floor=True)
            daily = _rq.daily_volume(company['id'], days)
        except Exception as e:
            current_app.logger.warning(f"HR funnel report failed: {e}")

        has_data = bool(funnel.get('sessions'))
        # Gap-free daily axis: a day without conversations is a zero.
        daily_labels, daily_data = _dense_daily_series(
            dict(zip(daily.get('labels', []), daily.get('data', []))), days)
        return render_template('fm/hr_funnel.html',
                               company=company,
                               funnel=funnel,
                               daily_labels=daily_labels,
                               daily_data=daily_data,
                               days=days,
                               has_data=has_data,
                               active_hr_page='funnel')

    @hr_dashboard_bp.route('/retention')
    def retention_dashboard():
        """HR-scoped learner-cohort retention (first-order-month triangle).

        Surfaces report_query.cohort_retention for the CURRENT company only.
        cohort_retention already suppresses sub-k cohorts inside the query layer
        (it drops any first-month cohort below k and sets anon_note), so no extra
        floor flag is needed — small cohorts simply never reach the template.
        """
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            months = int(request.args.get('months', 6))
        except (TypeError, ValueError):
            months = 6
        if months < 1:
            months = 1
        if months > 24:
            months = 24

        retention = {'cohorts': [], 'max_offset': months, 'months': months,
                     'company_id': company['id'], 'anon_note': None}
        try:
            import report_query as _rq
            retention = _rq.cohort_retention(company['id'], months)
        except Exception as e:
            current_app.logger.warning(f"HR retention report failed: {e}")

        has_data = bool(retention.get('cohorts'))
        return render_template('fm/hr_retention.html',
                               company=company,
                               retention=retention,
                               offsets=list(range(0, retention.get('max_offset', months) + 1)),
                               months=months,
                               has_data=has_data,
                               active_hr_page='retention')

    @hr_dashboard_bp.route('/employee-progress')
    def employee_progress():
        """Detailed employee progress tracking"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        
        # Get filters
        department_filter = request.args.get('department', '')
        status_filter = request.args.get('status', '')
        sort_by = request.args.get('sort', 'progress_desc')
        
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Build query with filters
            where_conditions = ["cu.company_id = %s"]
            params = [company['id']]
            
            if department_filter:
                where_conditions.append("cu.department = %s")
                params.append(department_filter)
            
            if status_filter:
                where_conditions.append("cu.status = %s")
                params.append(status_filter)
            
            # Sort options
            sort_options = {
                'name_asc': 'u.username ASC',
                'name_desc': 'u.username DESC',
                'progress_asc': 'avg_progress ASC',
                'progress_desc': 'avg_progress DESC',
                'courses_asc': 'courses_completed ASC',
                'courses_desc': 'courses_completed DESC',
                'engagement_asc': 'cu.total_chatbot_queries ASC',
                'engagement_desc': 'cu.total_chatbot_queries DESC'
            }
            
            order_by = sort_options.get(sort_by, 'avg_progress DESC')
            
            # Get detailed employee progress
            cur.execute(f"""
                SELECT 
                    cu.user_id, u.username, u.email,
                    cu.department, cu.job_title, cu.role, cu.employee_id,
                    cu.hire_date, cu.last_login, cu.last_chatbot_interaction,
                    cu.total_chatbot_queries, cu.status,
                    COUNT(DISTINCT co.id) as courses_enrolled,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as courses_completed,
                    COUNT(DISTINCT CASE WHEN (co.status IN ('approved', 'booked') AND COALESCE(co.completion_status, '') <> 'completed') THEN co.id END) as courses_in_progress,
                    COUNT(DISTINCT CASE WHEN co.completion_deadline < NOW() AND (NOT (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') AND co.status NOT IN ('cancelled', 'rejected')) THEN co.id END) as overdue_courses,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress,
                    COALESCE(SUM(elp.time_spent_minutes), 0) as total_time_spent,
                    COUNT(DISTINCT elp.learning_path_id) as learning_paths_enrolled,
                    manager.username as manager_name
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                LEFT JOIN users manager ON cu.manager_user_id = manager.id
                LEFT JOIN course_orders co ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                LEFT JOIN employee_learning_progress elp ON cu.user_id = elp.user_id AND cu.company_id = elp.company_id
                WHERE {' AND '.join(where_conditions)}
                GROUP BY cu.user_id, u.username, u.email, cu.department, cu.job_title, cu.role, 
                         cu.employee_id, cu.hire_date, cu.last_login, cu.last_chatbot_interaction,
                         cu.total_chatbot_queries, cu.status, manager.username
                ORDER BY {order_by}
            """, params)
            
            employees = cur.fetchall()
            
            # Get departments for filter
            cur.execute("SELECT DISTINCT department FROM company_users WHERE company_id = %s AND department IS NOT NULL AND department != '' ORDER BY department", (company['id'],))
            departments = [row['department'] for row in cur.fetchall()]
            
            # Get summary statistics
            cur.execute(f"""
                SELECT 
                    COUNT(DISTINCT cu.user_id) as total_count,
                    COUNT(DISTINCT CASE WHEN cu.status = 'active' THEN cu.user_id END) as active_count,
                    COALESCE(AVG(
                        (SELECT AVG(elp2.progress_percentage) 
                         FROM employee_learning_progress elp2 
                         WHERE elp2.user_id = cu.user_id AND elp2.company_id = cu.company_id)
                    ), 0) as overall_avg_progress,
                    COUNT(DISTINCT CASE WHEN cu.last_chatbot_interaction >= DATE_SUB(NOW(), INTERVAL 30 DAY) THEN cu.user_id END) as active_learners
                FROM company_users cu
                WHERE {' AND '.join(where_conditions)}
            """, params)
            
            summary_stats = cur.fetchone()
            
            cur.close()
            
            return render_template('fm/employee_progress.html',
                                 company=company,
                                 employees=employees,
                                 departments=departments,
                                 summary_stats=summary_stats,
                                 current_filters={
                                     'department': department_filter,
                                     'status': status_filter,
                                     'sort': sort_by
                                 },
                                 active_hr_page='dashboard')
            
        except Exception as e:
            current_app.logger.error(f"Error loading employee progress: {e}")
            flash("Kunne ikke indlæse data. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/learning-analytics')
    def learning_analytics():
        """Advanced learning analytics and insights"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        
        # Get time period filter
        period = request.args.get('period', '30d')
        period_days = {'7d': 7, '30d': 30, '90d': 90, '1y': 365}.get(period, 30)
        
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Learning trends over time
            cur.execute("""
                SELECT 
                    DATE(co.created_at) as date,
                    COUNT(DISTINCT co.id) as enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completions,
                    COUNT(DISTINCT co.user_id) as unique_learners
                FROM course_orders co
                WHERE co.company_id = %s AND co.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                GROUP BY DATE(co.created_at)
                ORDER BY date
            """, (company['id'], period_days))
            learning_trends = cur.fetchall()
            
            # Course popularity
            cur.execute("""
                SELECT 
                    co.product_title, co.product_handle,
                    COUNT(DISTINCT co.id) as enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completions,
                    ROUND(
                        COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) * 100.0 / 
                        COUNT(DISTINCT co.id), 1
                    ) as completion_rate,
                    COALESCE(AVG(CASE WHEN co.completion_date IS NOT NULL THEN DATEDIFF(co.completion_date, co.created_at) END), 0) as avg_completion_days,
                    COALESCE(SUM(CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.price END), 0) as revenue
                FROM course_orders co
                WHERE co.company_id = %s AND co.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                GROUP BY co.product_title, co.product_handle
                HAVING enrollments > 0
                ORDER BY enrollments DESC
                LIMIT 10
            """, (company['id'], period_days))
            popular_courses = cur.fetchall()
            
            # Department learning comparison
            cur.execute("""
                SELECT 
                    cu.department,
                    COUNT(DISTINCT cu.user_id) as total_employees,
                    COUNT(DISTINCT co.user_id) as employees_with_training,
                    COUNT(DISTINCT co.id) as total_enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completions,
                    COALESCE(SUM(CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.price END), 0) as training_investment,
                    ROUND(
                        COUNT(DISTINCT co.user_id) * 100.0 / COUNT(DISTINCT cu.user_id), 1
                    ) as participation_rate,
                    ROUND(
                        COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) * 100.0 / 
                        NULLIF(COUNT(DISTINCT co.id), 0), 1
                    ) as completion_rate
                FROM company_users cu
                LEFT JOIN course_orders co ON cu.user_id = co.user_id AND cu.company_id = co.company_id 
                    AND co.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                WHERE cu.company_id = %s AND cu.status = 'active'
                GROUP BY cu.department
                ORDER BY participation_rate DESC
            """, (period_days, company['id']))
            department_comparison = cur.fetchall()
            
            # Learning path effectiveness
            cur.execute("""
                SELECT 
                    lp.path_name, lp.path_category, lp.difficulty_level,
                    COUNT(DISTINCT elp.user_id) as enrolled_users,
                    COUNT(DISTINCT CASE WHEN elp.completed_at IS NOT NULL THEN elp.user_id END) as completed_users,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress,
                    COALESCE(AVG(elp.time_spent_minutes), 0) as avg_time_spent,
                    COALESCE(AVG(CASE WHEN elp.completed_at IS NOT NULL THEN DATEDIFF(elp.completed_at, elp.started_at) END), 0) as avg_completion_days
                FROM learning_paths lp
                LEFT JOIN employee_learning_progress elp ON lp.id = elp.learning_path_id
                    AND elp.started_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                WHERE lp.company_id = %s AND lp.is_active = 1
                GROUP BY lp.id, lp.path_name, lp.path_category, lp.difficulty_level
                ORDER BY enrolled_users DESC
            """, (period_days, company['id']))
            learning_path_effectiveness = cur.fetchall()
            
            # Engagement patterns
            cur.execute("""
                SELECT 
                    HOUR(ci.created_at) as hour_of_day,
                    COUNT(DISTINCT ci.id) as interactions,
                    COUNT(DISTINCT ci.username) as unique_users,
                    COALESCE(AVG(ci.interaction_quality_score), 0) as avg_quality
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                JOIN company_users cu ON u.id = cu.user_id
                WHERE cu.company_id = %s AND ci.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                GROUP BY HOUR(ci.created_at)
                ORDER BY hour_of_day
            """, (company['id'], period_days))
            hourly_engagement = cur.fetchall()
            
            # Skills gap analysis (based on course categories)
            cur.execute("""
                SELECT 
                    CASE 
                        WHEN co.product_title LIKE '%ledelse%' OR co.product_title LIKE '%leadership%' THEN 'Leadership'
                        WHEN co.product_title LIKE '%projekt%' OR co.product_title LIKE '%project%' THEN 'Project Management'
                        WHEN co.product_title LIKE '%kommunikation%' OR co.product_title LIKE '%communication%' THEN 'Communication'
                        WHEN co.product_title LIKE '%it%' OR co.product_title LIKE '%tech%' THEN 'Technology'
                        WHEN co.product_title LIKE '%salg%' OR co.product_title LIKE '%sales%' THEN 'Sales'
                        ELSE 'Other'
                    END as skill_category,
                    COUNT(DISTINCT co.id) as demand,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as supply,
                    COUNT(DISTINCT co.user_id) as interested_employees,
                    ROUND(
                        COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) * 100.0 / 
                        COUNT(DISTINCT co.id), 1
                    ) as fulfillment_rate
                FROM course_orders co
                WHERE co.company_id = %s AND co.created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                GROUP BY skill_category
                ORDER BY demand DESC
            """, (company['id'], period_days))
            skills_gap_analysis = cur.fetchall()
            
            cur.close()

            # Prepare chart data. The trend is gap-free: a day without orders is
            # a zero, not a missing point. A year is bucketed by month so the
            # line stays readable (365 daily points are noise). Labels stay ISO
            # (YYYY-MM-DD / YYYY-MM); the chart formats them via xFormat.
            enr_by_day = {t['date']: int(t.get('enrollments') or 0) for t in learning_trends if t.get('date')}
            comp_by_day = {t['date']: int(t.get('completions') or 0) for t in learning_trends if t.get('date')}
            trend_days, trend_enr = _dense_daily_series(enr_by_day, period_days)
            _, trend_comp = _dense_daily_series(comp_by_day, period_days)
            if period_days > 90:
                buckets = {}
                for d, e, c in zip(trend_days, trend_enr, trend_comp):
                    b = buckets.setdefault(d[:7], [0, 0])
                    b[0] += e
                    b[1] += c
                trend_labels = sorted(buckets)
                trend_enr = [buckets[k][0] for k in trend_labels]
                trend_comp = [buckets[k][1] for k in trend_labels]
            else:
                trend_labels = trend_days

            # Course-title keyword buckets come out of SQL as English keys.
            _category_da = {'Leadership': 'Ledelse', 'Project Management': 'Projektledelse',
                            'Communication': 'Kommunikation', 'Technology': 'IT og teknologi',
                            'Sales': 'Salg', 'Other': 'Andet'}

            # Department comparison: k-floored on head-count before charting.
            department_chart, department_anon = _kanon_department_rows(
                department_comparison, 'total_employees')

            chart_data = {
                'learning_trends': {
                    'dates': trend_labels,
                    'enrollments': trend_enr,
                    'completions': trend_comp,
                    'granularity': 'month' if period_days > 90 else 'day',
                },
                'hourly_engagement': {
                    'hours': [f"{hour:02d}:00" for hour in range(24)],
                    'interactions': [0] * 24
                }
            }

            # ── Hourly engagement (k-anon-safe) ──────────────────────────────
            # The hour buckets are company-aggregated interaction counts, but an
            # hour in which only a single learner was active re-identifies that
            # person's behavioural pattern. Suppress (zero out) any hour whose
            # distinct-user cohort is below k BEFORE it reaches the chart; the
            # rest carries aggregate counts only. Fail closed if k-anon is
            # unavailable: with no proof a bucket is >= k we surface nothing.
            engagement_anon = None
            _eng_suppressed = 0
            for engagement in hourly_engagement:
                hod = engagement.get('hour_of_day')
                if hod is None or not (0 <= int(hod) < 24):
                    continue
                cohort = int(engagement.get('unique_users') or 0)
                if _kanon is not None:
                    safe = _kanon.is_cohort_safe(cohort)
                else:
                    safe = False  # fail closed
                if safe:
                    chart_data['hourly_engagement']['interactions'][int(hod)] = \
                        int(engagement.get('interactions') or 0)
                elif int(engagement.get('interactions') or 0) > 0:
                    _eng_suppressed += 1
            if _eng_suppressed:
                engagement_anon = (_kanon.anon_note() if _kanon is not None
                                   else 'Timer med få aktive medarbejdere er skjult '
                                        'af hensyn til anonymitet')

            # ── Learning-path effectiveness (k-anon-safe) ────────────────────
            # Per-path averages (progress / completion / days) computed over the
            # enrolled cohort. A path with fewer than k enrolled learners exposes
            # an individual's progress, so suppress sub-k paths before charting.
            path_effectiveness = []
            path_anon = None
            try:
                candidates = []
                for row in learning_path_effectiveness:
                    enrolled = int(row.get('enrolled_users') or 0)
                    if enrolled <= 0:
                        continue  # never-started paths carry no learner signal
                    completed = int(row.get('completed_users') or 0)
                    candidates.append({
                        'path_name': row.get('path_name') or 'Uden navn',
                        'enrolled_users': enrolled,
                        'completed_users': completed,
                        'completion_rate': round(completed * 100.0 / enrolled, 1),
                        'avg_progress': round(float(row.get('avg_progress') or 0), 1),
                        'avg_completion_days': round(float(row.get('avg_completion_days') or 0), 1),
                    })
                if _kanon is not None:
                    kept, note = _kanon.suppress_small_groups(candidates, 'enrolled_users')
                    kept = [r for r in kept if isinstance(r, dict) and 'enrolled_users' in r]
                    if note and note.get('suppressed'):
                        path_anon = note.get('note_da')
                else:
                    kept = []  # fail closed
                    if candidates:
                        path_anon = ('Forløb med få deltagere er skjult af hensyn '
                                     'til anonymitet')
                kept.sort(key=lambda r: r.get('enrolled_users', 0), reverse=True)
                path_effectiveness = kept[:8]
            except Exception as e:
                current_app.logger.error(f"Error building learning-path effectiveness chart: {e}")
                path_effectiveness = []

            # ── Course-category throughput (k-anon-safe) ─────────────────────
            # NOTE: this is ORDER-based throughput — demand = orders placed,
            # supply = orders completed, per course-title keyword category. It is
            # NOT a skill-competency demand/supply signal, so it is labelled as
            # bestilte vs. gennemførte kurser (order-vs-completion volume) to
            # avoid misrepresenting order volume as skill demand. Cohort is the
            # distinct employees who ordered in the category; suppress sub-k.
            category_throughput = []
            category_anon = None
            try:
                candidates = []
                for row in skills_gap_analysis:
                    ordered = int(row.get('demand') or 0)
                    if ordered <= 0:
                        continue
                    completed = int(row.get('supply') or 0)
                    candidates.append({
                        'skill_category': _category_da.get(row.get('skill_category'), row.get('skill_category') or 'Andet'),
                        'ordered': ordered,
                        'completed': completed,
                        'interested_employees': int(row.get('interested_employees') or 0),
                        'fulfillment_rate': float(row.get('fulfillment_rate') or 0),
                    })
                if _kanon is not None:
                    kept, note = _kanon.suppress_small_groups(candidates, 'interested_employees')
                    kept = [r for r in kept if isinstance(r, dict) and 'interested_employees' in r]
                    if note and note.get('suppressed'):
                        category_anon = note.get('note_da')
                else:
                    kept = []  # fail closed
                    if candidates:
                        category_anon = ('Kategorier med få medarbejdere er skjult '
                                         'af hensyn til anonymitet')
                kept.sort(key=lambda r: r.get('ordered', 0), reverse=True)
                category_throughput = kept
            except Exception as e:
                current_app.logger.error(f"Error building course-category throughput chart: {e}")
                category_throughput = []

            # AI usage block (absorbed from Virksomheds-BI, N-4.1)
            ai_usage, ai_daily, headcount = {}, [], {}
            try:
                # The cursor above was closed after the main queries; a closed
                # MySQLdb cursor raises on execute, which silently emptied this
                # block in production. Open a fresh one.
                cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
                cur.execute("""
                    SELECT COUNT(*) AS total_interactions, COUNT(DISTINCT username) AS unique_users,
                           COALESCE(AVG(response_time_ms), 0) AS avg_response_time,
                           COALESCE(AVG(interaction_quality_score), 0) AS avg_quality
                    FROM chatbot_interactions WHERE company_id = %s AND created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                """, (company['id'], period_days))
                ai_usage = cur.fetchone() or {}
                cur.execute("""
                    SELECT DATE(created_at) AS day, COUNT(*) AS interactions FROM chatbot_interactions
                    WHERE company_id = %s AND created_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
                    GROUP BY DATE(created_at) ORDER BY day
                """, (company['id'], period_days))
                _ai_days, _ai_vals = _dense_daily_series(
                    {r['day']: int(r['interactions'] or 0) for r in cur.fetchall() if r.get('day')}, period_days)
                ai_daily = [{'day': d, 'interactions': v} for d, v in zip(_ai_days, _ai_vals)]
                cur.execute("""
                    SELECT COUNT(*) AS total,
                           COUNT(CASE WHEN status = 'active' THEN 1 END) AS active,
                           COUNT(CASE WHEN added_at >= DATE_SUB(NOW(), INTERVAL %s DAY) THEN 1 END) AS new_hires
                    FROM company_users WHERE company_id = %s
                """, (period_days, company['id']))
                headcount = cur.fetchone() or {}
                cur.close()
            except Exception as ai_err:
                current_app.logger.warning(f"Learning analytics AI block skipped: {ai_err}")

            return render_template('fm/learning_analytics.html',
                                 ai_usage=ai_usage, ai_daily=ai_daily, headcount=headcount,
                                 company=company,
                                 period=period,
                                 learning_trends=learning_trends,
                                 popular_courses=popular_courses,
                                 department_comparison=department_comparison,
                                 department_chart=department_chart,
                                 department_anon=department_anon,
                                 learning_path_effectiveness=learning_path_effectiveness,
                                 hourly_engagement=hourly_engagement,
                                 skills_gap_analysis=skills_gap_analysis,
                                 chart_data=chart_data,
                                 engagement_anon=engagement_anon,
                                 path_effectiveness=path_effectiveness,
                                 path_anon=path_anon,
                                 category_throughput=category_throughput,
                                 category_anon=category_anon,
                                 active_hr_page='learning_analytics')
            
        except Exception as e:
            current_app.logger.error(f"Error loading learning analytics: {e}")
            flash("Læringsanalysen kunne ikke indlæses. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/reports')
    def reports():
        """HR Reports and data export"""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        report_summary = {
            'employees': 0,
            'departments': 0,
            'orders': 0,
            'completed_orders': 0,
            'completion_rate': 0,
            'skill_targets': 0,
            'skills_recorded': 0,
            'training_spend': 0,
        }
        department_rows = []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT COUNT(DISTINCT user_id) AS employees,
                       COUNT(DISTINCT department) AS departments
                FROM company_users
                WHERE company_id = %s AND status = 'active'
            """, (company['id'],))
            row = cur.fetchone() or {}
            report_summary['employees'] = row.get('employees') or 0
            report_summary['departments'] = row.get('departments') or 0

            cur.execute("""
                SELECT COUNT(*) AS orders,
                       COUNT(CASE WHEN (status = 'completed' OR COALESCE(completion_status, '') = 'completed') THEN 1 END) AS completed_orders,
                       COALESCE(SUM(CASE WHEN status NOT IN ('cancelled', 'rejected') THEN price END), 0) AS training_spend
                FROM course_orders
                WHERE company_id = %s
            """, (company['id'],))
            row = cur.fetchone() or {}
            report_summary['orders'] = row.get('orders') or 0
            report_summary['completed_orders'] = row.get('completed_orders') or 0
            report_summary['training_spend'] = float(row.get('training_spend') or 0)
            report_summary['completion_rate'] = round(
                (report_summary['completed_orders'] / report_summary['orders']) * 100,
                1
            ) if report_summary['orders'] else 0

            cur.execute("SELECT COUNT(*) AS cnt FROM company_skill_targets WHERE company_id = %s", (company['id'],))
            report_summary['skill_targets'] = (cur.fetchone() or {}).get('cnt') or 0
            cur.execute("SELECT COUNT(*) AS cnt FROM employee_skills_matrix WHERE company_id = %s", (company['id'],))
            report_summary['skills_recorded'] = (cur.fetchone() or {}).get('cnt') or 0

            cur.execute("""
                SELECT cu.department,
                       COUNT(DISTINCT cu.user_id) AS employees,
                       COUNT(DISTINCT co.id) AS orders,
                       COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) AS completed,
                       COALESCE(SUM(CASE WHEN co.status NOT IN ('cancelled', 'rejected') THEN co.price END), 0) AS spend
                FROM company_users cu
                LEFT JOIN course_orders co ON co.user_id = cu.user_id AND co.company_id = cu.company_id
                WHERE cu.company_id = %s AND cu.status = 'active'
                GROUP BY cu.department
                ORDER BY employees DESC, cu.department
                LIMIT 8
            """, (company['id'],))
            department_rows = cur.fetchall()
            cur.close()
        except Exception as e:
            current_app.logger.warning(f"HR reports summary error: {e}")
        # Per-department completion/spend is a people-level breakdown: k-floor it.
        department_rows, department_anon = _kanon_department_rows(department_rows, 'employees')

        import report_exports
        report_cards = [
            {'type': k, 'title': v[0], 'description': v[1], 'icon': v[2]}
            for k, v in report_exports.REPORTS.items()
        ]
        schedules, departments = [], []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""SELECT id, report_type, cadence, department, enabled, last_sent_at
                           FROM company_report_schedules WHERE company_id = %s ORDER BY id""", (company['id'],))
            schedules = cur.fetchall() or []
            cur.execute("SELECT DISTINCT department FROM company_users WHERE company_id = %s "
                        "AND department IS NOT NULL ORDER BY department", (company['id'],))
            departments = [r['department'] for r in cur.fetchall()]
            cur.close()
        except Exception as e:
            current_app.logger.warning(f"HR report schedules skipped: {e}")
        for s in schedules:
            meta = report_exports.REPORTS.get(report_exports.resolve(s['report_type']) or '')
            s['title'] = meta[0] if meta else s['report_type']
            s['cadence_label'] = {'daily': 'dagligt', 'weekly': 'ugentligt', 'monthly': 'månedligt'}.get(s['cadence'], s['cadence'])

        return render_template('fm/hr_reports.html',
                               company=company,
                               report_summary=report_summary,
                               department_rows=department_rows,
                               department_anon=department_anon,
                               report_cards=report_cards,
                               schedules=schedules, departments=departments,
                               can_schedule=can('company.reports'),
                               filt_department=request.args.get('department', ''),
                               filt_from=request.args.get('from', ''), filt_to=request.args.get('to', ''),
                               active_hr_page='reports')

    @hr_dashboard_bp.route('/export/<report_type>')
    def export_report(report_type):
        """Export an HR report as Excel-friendly CSV (UTF-8 BOM, filters)."""
        auth_check = require_hr_manager_access(cap='hr.reports.export')
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomheden blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        import report_exports

        def _back():
            # Return to the page the export was started from (e.g. Læringsanalyse),
            # falling back to the reports page, so a failed/empty export keeps context.
            ref = request.referrer or ''
            if ref.startswith(request.host_url):
                return redirect(ref)
            return redirect(url_for('hr_dashboard.reports'))

        key = report_exports.resolve(report_type)
        if not key:
            flash("Ukendt rapporttype.", "danger")
            return _back()
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            headers, rows = report_exports.build(
                cur, company['id'], key, department=request.args.get('department') or None,
                date_from=request.args.get('from') or None, date_to=request.args.get('to') or None)
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error exporting report: {e}")
            flash("Rapporten kunne ikke hentes lige nu. Prøv igen om lidt.", "danger")
            return _back()

        if not rows:
            flash("Ingen data matcher dine valg endnu. Justér filtrene, eller prøv igen, når der er aktivitet.", "warning")
            return _back()

        return current_app.response_class(
            report_exports.to_csv(headers, rows),
            mimetype='text/csv',
            headers={'Content-Disposition':
                     f'attachment; filename={key}_{re.sub(r"[^A-Za-z0-9_-]+", "-", str(company.get("company_slug") or "virksomhed"))}_{datetime.now().strftime("%Y%m%d")}.csv'})

    # ── Scheduled reports (N-4.2) ──
    @hr_dashboard_bp.route('/reports/schedules/<int:schedule_id>/<action>', methods=['POST'])
    def report_schedule_action(schedule_id, action):
        """Pause, resume or cancel a scheduled report (company-scoped)."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        if action not in ('pause', 'resume', 'cancel'):
            flash("Ukendt handling.", "danger")
            return redirect(url_for('hr_dashboard.reports'))
        if not can('company.reports'):
            flash("Kun HR-ledere kan ændre planlagte rapporter.", "danger")
            return redirect(url_for('hr_dashboard.reports'))
        conn = current_app.mysql.connection
        cur = conn.cursor()
        if action == 'cancel':
            cur.execute("DELETE FROM company_report_schedules WHERE id = %s AND company_id = %s",
                        (schedule_id, company['id']))
        else:
            cur.execute("UPDATE company_report_schedules SET enabled = %s WHERE id = %s AND company_id = %s",
                        (1 if action == 'resume' else 0, schedule_id, company['id']))
        changed = cur.rowcount
        conn.commit()
        cur.close()
        flash({'pause': "Rapportplanen er sat på pause.", 'resume': "Rapportplanen er genoptaget.",
               'cancel': "Rapportplanen er slettet."}[action] if changed else "Planen blev ikke fundet.",
              "success" if changed else "warning")
        return redirect(url_for('hr_dashboard.reports'))

    @hr_dashboard_bp.route('/reports/schedules/add', methods=['POST'])
    def report_schedule_add():
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        if not can('company.reports'):
            flash("Kun HR-ledere kan planlægge rapporter.", "danger")
            return redirect(url_for('hr_dashboard.reports'))
        import report_exports
        key = report_exports.resolve(request.form.get('report_type', ''))
        cadence = request.form.get('cadence', '')
        if not key or cadence not in ('daily', 'weekly', 'monthly'):
            flash("Vælg en rapport og en hyppighed.", "danger")
            return redirect(url_for('hr_dashboard.reports'))
        conn = current_app.mysql.connection
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO company_report_schedules (company_id, report_type, cadence, department, created_by, enabled)
            VALUES (%s, %s, %s, %s, %s, 1)
            ON DUPLICATE KEY UPDATE cadence = VALUES(cadence), enabled = 1
        """, (company['id'], key, cadence, (request.form.get('department') or None), session.get('user_id')))
        conn.commit()
        cur.close()
        flash("Rapporten er planlagt. Den sendes til HR-ledere på e-mail.", "success")
        return redirect(url_for('hr_dashboard.reports'))

    @hr_dashboard_bp.route('/employee/<int:user_id>/details')
    def employee_details(user_id):
        """Detailed view of individual employee progress"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Get employee details
            cur.execute("""
                SELECT
                    cu.*, u.username, u.email,
                    manager.username as manager_name,
                    COUNT(DISTINCT co.id) as total_enrollments,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) as completed_courses,
                    COUNT(DISTINCT CASE WHEN (co.status IN ('approved', 'booked') AND COALESCE(co.completion_status, '') <> 'completed') THEN co.id END) as in_progress_courses,
                    COALESCE(SUM(elp.time_spent_minutes), 0) as total_learning_time
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                LEFT JOIN users manager ON cu.manager_user_id = manager.id
                LEFT JOIN course_orders co ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                LEFT JOIN employee_learning_progress elp ON cu.user_id = elp.user_id AND cu.company_id = elp.company_id
                WHERE cu.company_id = %s AND cu.user_id = %s
                GROUP BY cu.id, u.username, u.email, manager.username
            """, (company['id'], user_id))

            employee = cur.fetchone()
            if not employee:
                flash("Medarbejder ikke fundet.", "danger")
                return redirect(url_for('companies.employees'))

            # S-2.3: a department head only sees people in their own department.
            _scope = _dept_scope(company)
            if _scope is not None and (employee.get('department') or '') != _scope:
                flash("Du kan kun se medarbejdere i din egen afdeling.", "danger")
                return redirect(url_for('hr_dashboard.my_department'))

            # Get course history
            cur.execute("""
                SELECT
                    co.product_title, co.product_handle, co.price,
                    co.created_at as enrollment_date,
                    co.completion_status, co.completion_date,
                    co.completion_deadline,
                    elp.progress_percentage, elp.time_spent_minutes,
                    elp.last_accessed
                FROM course_orders co
                LEFT JOIN employee_learning_progress elp ON co.user_id = elp.user_id
                    AND co.product_handle = elp.course_handle AND co.company_id = elp.company_id
                WHERE co.company_id = %s AND co.user_id = %s
                ORDER BY co.created_at DESC
            """, (company['id'], user_id))

            course_history = cur.fetchall()

            # Get chatbot interaction summary
            cur.execute("""
                SELECT
                    DATE(ci.created_at) as interaction_date,
                    COUNT(*) as daily_interactions,
                    COALESCE(AVG(ci.interaction_quality_score), 0) as avg_quality
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                WHERE u.id = %s
                    AND ci.created_at >= DATE_SUB(NOW(), INTERVAL 30 DAY)
                GROUP BY DATE(ci.created_at)
                ORDER BY interaction_date DESC
                LIMIT 30
            """, (user_id,))

            interaction_history = cur.fetchall()

            # Get employee skills — merge from both enterprise and chatbot profile tables
            employee_skills = []
            seen_skills = set()

            # 1) Enterprise skills matrix (HR-managed)
            cur.execute("""
                SELECT skill_name, current_level, target_level, recommended_courses
                FROM employee_skills_matrix
                WHERE employee_id = %s AND company_id = %s
                ORDER BY skill_name
            """, (user_id, company['id']))
            for sk in cur.fetchall():
                employee_skills.append(sk)
                seen_skills.add(sk['skill_name'].lower())

            # 2) Chatbot profile skills (user_skills table, keyed by username)
            emp_username = employee.get('username', '')
            if emp_username:
                try:
                    cur.execute("""
                        SELECT skill_name, skill_level, source
                        FROM user_skills
                        WHERE username = %s
                        ORDER BY skill_name
                    """, (emp_username,))
                    # CANONICAL SCALE 1-5: same mapping as hr_tools.SKILL_LEVEL_MAP
                    # and the SQL level_maps above, so the employee detail view
                    # agrees with the dashboard radar/KPIs.
                    level_map = {'begynder': 1, 'mellem': 2, 'avanceret': 4, 'ekspert': 5}
                    for chatbot_sk in cur.fetchall():
                        if chatbot_sk['skill_name'].lower() not in seen_skills:
                            employee_skills.append({
                                'skill_name': chatbot_sk['skill_name'],
                                'current_level': level_map.get(chatbot_sk['skill_level'], 2),
                                'target_level': 0,
                                'recommended_courses': None,
                                'source': chatbot_sk.get('source', 'chatbot')
                            })
                            seen_skills.add(chatbot_sk['skill_name'].lower())
                except Exception:
                    pass  # user_skills table may not exist yet

            # 3) Chatbot profile: education
            employee_education = []
            if emp_username:
                try:
                    cur.execute("""
                        SELECT degree, institution, year_completed, description
                        FROM user_education
                        WHERE username = %s
                        ORDER BY year_completed DESC
                    """, (emp_username,))
                    employee_education = cur.fetchall()
                except Exception:
                    pass

            # 4) Chatbot profile: experience
            employee_experience = []
            if emp_username:
                try:
                    cur.execute("""
                        SELECT title, company, start_year, end_year, is_current, description
                        FROM user_experience
                        WHERE username = %s
                        ORDER BY COALESCE(end_year, 9999) DESC, start_year DESC
                    """, (emp_username,))
                    employee_experience = cur.fetchall()
                except Exception:
                    pass

            # 5) Chatbot profile: completed courses
            employee_completed_courses = []
            if emp_username:
                try:
                    cur.execute("""
                        SELECT course_title, vendor, completed_date
                        FROM user_completed_courses
                        WHERE username = %s
                        ORDER BY added_at DESC
                    """, (emp_username,))
                    employee_completed_courses = cur.fetchall()
                except Exception:
                    pass

            # 6) Chatbot sessions for this employee
            cur.execute("""
                SELECT 
                    ci.session_id, 
                    COUNT(*) as query_count, 
                    MIN(ci.created_at) as started_at, 
                    MAX(ci.created_at) as last_activity
                FROM chatbot_interactions ci
                JOIN users u ON ci.username = u.username
                WHERE u.id = %s
                GROUP BY ci.session_id
                ORDER BY last_activity DESC
            """, (user_id,))
            chatbot_sessions = cur.fetchall()

            cur.close()

            return render_template('fm/employee_details.html',
                                 company=company,
                                 employee=employee,
                                 course_history=course_history,
                                 interaction_history=interaction_history,
                                 chatbot_sessions=chatbot_sessions,
                                 employee_skills=employee_skills,
                                 employee_education=employee_education,
                                 employee_experience=employee_experience,
                                 employee_completed_courses=employee_completed_courses,
                                 active_hr_page='employee_progress')

        except Exception as e:
            current_app.logger.error(f"Error loading employee details: {e}")
            flash("Fejl ved indlæsning af medarbejderdetaljer.", "danger")
            return redirect(url_for('companies.employees'))

    # ── Employee goals with per-goal sharing (N-3.5 UI on top of S-4.4 data rules) ──
    # One set of routes serves two callers: browsers (Accept: text/html) get the
    # page / a flash + redirect, JSON callers get JSON. Permissions are Part A's
    # matrix: department heads may view their own department, only HR manages.

    def _wants_html():
        return (not request.is_json) and 'text/html' in (request.headers.get('Accept') or '')

    @hr_dashboard_bp.route('/employee/<int:user_id>/goals', methods=['GET'])
    def employee_goals(user_id):
        """Two sections: "Delt med medarbejderen" and "Kun synligt for HR"."""
        html = _wants_html()
        auth_check = require_hr_manager_access(as_json=not html, cap='hr.employees.view')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company or not _employee_in_scope(company, user_id):
            if not html:
                return jsonify({'success': False, 'message': 'Medarbejder ikke fundet.'}), 404
            flash("Medarbejderen blev ikke fundet i din virksomhed.", "danger")
            return redirect(url_for('hr_dashboard.employee_progress'))
        import goal_sharing_ui as goal_sharing
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        try:
            shared, private = goal_sharing.list_goals_for_hr(cur, company['id'], user_id, conn=conn)
            emp = goal_sharing.employee_in_company(cur, company['id'], user_id) if html else None
            # The employee's own goals: only the ones they chose to share with this company.
            from_employee = []
            try:
                import goal_service
                from app1.user_profile_db import ensure_tables
                ensure_tables()  # adds the sharing columns on first use in this process
                from_employee = goal_service.for_hr(cur, company['id'], user_id)['shared_by_employee']
            except Exception:
                current_app.logger.warning("employee-shared goals unavailable", exc_info=True)
        finally:
            cur.close()
        if not html:
            return jsonify({'success': True, 'delt_med_medarbejderen': shared, 'kun_synligt_for_hr': private,
                            'delt_af_medarbejderen': from_employee})
        return render_template('fm/employee_goals_hr.html', company=company, employee=emp,
                               shared=shared, private=private, from_employee=from_employee)

    @hr_dashboard_bp.route('/goals/<int:goal_id>/status', methods=['POST'])
    def employee_goal_status(goal_id):
        """HR moves a goal it wrote between active, paused and done."""
        auth_check = require_hr_manager_access(cap='hr.employees.manage')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        import goal_service
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        try:
            employee_id = goal_service.hr_goal_employee(cur, company['id'], goal_id)
            if employee_id is None or not _employee_in_scope(company, employee_id):
                flash("Målet blev ikke fundet.", "danger")
                return redirect(url_for('hr_dashboard.employee_progress'))
            goal_service.set_hr_goal_status(cur, company['id'], goal_id, request.form.get('status'))
            conn.commit()
        except ValueError as e:
            conn.rollback()
            flash(str(e), "danger")
            return redirect(url_for('hr_dashboard.employee_progress'))
        finally:
            cur.close()
        try:
            import learner_context
            learner_context.clear_cache()
        except Exception:
            pass
        flash("Målets status er opdateret.", "success")
        return redirect(url_for('hr_dashboard.employee_goals', user_id=employee_id))

    @hr_dashboard_bp.route('/employee/<int:user_id>/goals/add', methods=['POST'])
    def employee_goal_add(user_id):
        auth_check = require_hr_manager_access(cap='hr.employees.manage')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company or not _employee_in_scope(company, user_id):
            flash("Medarbejderen blev ikke fundet i din virksomhed.", "danger")
            return redirect(url_for('hr_dashboard.employee_progress'))
        import goal_sharing_ui as goal_sharing
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        res = goal_sharing.add_goal(
            cur, company_id=company['id'], employee_id=user_id, title=request.form.get('title'),
            description=request.form.get('description'), target_date=request.form.get('target_date'),
            share=bool(request.form.get('share')), actor_user_id=session.get('user_id'),
            note=request.form.get('note'), conn=conn)
        conn.commit()
        cur.close()
        flash("Målet er oprettet." if res.get('success') else res.get('message', 'Kunne ikke oprette målet.'),
              "success" if res.get('success') else "danger")
        return redirect(url_for('hr_dashboard.employee_goals', user_id=user_id))

    @hr_dashboard_bp.route('/goals/<int:goal_id>/share', methods=['POST'])
    def employee_goal_share(goal_id):
        """Toggle "Del med medarbejder" on one goal (audit-logged, learner notified)."""
        html = _wants_html()
        auth_check = require_hr_manager_access(as_json=not html, cap='hr.employees.manage')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            if not html:
                return jsonify({'success': False, 'message': 'Virksomhed ikke fundet.'}), 404
            return redirect(url_for('auth.login'))
        data = request.get_json(silent=True) or request.form
        shared = str(data.get('shared', '')).lower() in ('1', 'true', 'on', 'ja')
        note = (data.get('note') or '').strip() or None
        import goal_sharing_ui as goal_sharing
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        try:
            res = goal_sharing.set_shared(cur, company_id=company['id'], goal_id=goal_id, shared=shared,
                                          actor_user_id=session.get('user_id'), note=note, conn=conn)
            conn.commit()
        finally:
            cur.close()
        if res.get('success'):
            try:
                import learner_context
                learner_context.clear_cache()
            except Exception:
                pass
        if not html:
            if not res.get('success'):
                return jsonify({'success': False, 'message': res.get('message', 'Målet blev ikke fundet.')}), 404
            return jsonify({'success': True, 'goal_id': goal_id, 'shared': shared})
        if not res.get('success') or not res.get('employee_id'):
            flash(res.get('message', 'Kunne ikke ændre deling.'), "danger")
            return redirect(url_for('hr_dashboard.employee_progress'))
        flash("Målet er nu delt med medarbejderen." if shared else "Målet er nu kun synligt for HR.", "success")
        return redirect(url_for('hr_dashboard.employee_goals', user_id=res['employee_id']))

    @hr_dashboard_bp.route('/employee/<int:user_id>/reset-password', methods=['POST'])
    def reset_employee_password(user_id):
        """HR sends the employee a one-time reset LINK (S-2.4). HR never sees,
        chooses or relays a password."""
        auth_check = require_hr_manager_access(cap='hr.employees.manage')
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Verify employee belongs to this company
            cur.execute("""
                SELECT cu.user_id, u.username, u.email
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                WHERE cu.company_id = %s AND cu.user_id = %s
            """, (company['id'], user_id))
            emp = cur.fetchone()

            if not emp:
                flash("Medarbejder ikke fundet.", "danger")
                cur.close()
                return redirect(url_for('companies.employees'))

            if not emp.get('email'):
                flash("Medarbejderen har ingen e-mailadresse, så der kan ikke sendes et link.", "danger")
                cur.close()
                return redirect(url_for('hr_dashboard.employee_details', user_id=user_id))

            cur.execute("""
                INSERT INTO audit_log (company_id, user_id, action_type, resource_type, resource_id, details)
                VALUES (%s, %s, 'password_reset_link', 'user', %s, %s)
            """, (company['id'], session.get('user_id'), str(user_id),
                  json.dumps({"target_username": emp['username'], "sent_by": session.get('user')})))
            current_app.mysql.connection.commit()
            cur.close()

            # Nobody reads out a password any more: the employee gets a one-time
            # link by e-mail and chooses their own (N-2.1 / S-2.4, Part A token flow).
            from account_flows import send_reset_link
            if send_reset_link(user_id, actor=session.get('user') or 'hr',
                               user={'id': user_id, 'email': emp['email'], 'username': emp['username']}):
                flash(f"Vi har sendt et link til at nulstille adgangskoden til {emp['email']}.", "success")
            else:
                flash("Linket kunne ikke sendes lige nu. Tjek e-mailopsætningen under Systemstatus, og prøv igen.", "danger")
            return redirect(url_for('hr_dashboard.employee_details', user_id=user_id))

        except Exception as e:
            current_app.logger.error(f"Error sending reset link: {e}")
            flash("Fejl ved afsendelse af nulstillingslink.", "danger")
            return redirect(url_for('hr_dashboard.employee_details', user_id=user_id))

    @hr_dashboard_bp.route('/employee/<int:user_id>/toggle-status', methods=['POST'])
    def toggle_employee_status(user_id):
        """Activate or deactivate an employee"""
        auth_check = require_hr_manager_access(cap='hr.employees.manage')
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        new_status = request.form.get('new_status', 'inactive')
        if new_status not in ('active', 'inactive'):
            new_status = 'inactive'

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                UPDATE company_users SET status = %s, updated_at = NOW()
                WHERE company_id = %s AND user_id = %s
            """, (new_status, company['id'], user_id))

            cur.execute("""
                INSERT INTO audit_log (company_id, user_id, action_type, resource_type, resource_id, details)
                VALUES (%s, %s, 'status_changed', 'user', %s, %s)
            """, (company['id'], session.get('user_id'), str(user_id),
                  json.dumps({"new_status": new_status, "changed_by": session.get('user')})))

            current_app.mysql.connection.commit()
            cur.close()

            if new_status != 'active':
                # S-1.10: end the deactivated user's session access right away.
                try:
                    from auth_decorators import invalidate_session_cache
                    invalidate_session_cache(user_id)
                except Exception:
                    pass

            label = 'aktiveret' if new_status == 'active' else 'deaktiveret'
            flash(f"Medarbejder er {label}.", "success")
        except Exception as e:
            current_app.logger.error(f"Error toggling status: {e}")
            flash("Fejl ved statusaendring.", "danger")

        return redirect(url_for('hr_dashboard.employee_details', user_id=user_id))

    @hr_dashboard_bp.route('/notifications')
    def notifications():
        """HR notifications and alerts"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check

        # N-3.2: one canonical notification page for everyone. This route used to
        # pass the wrong variable and always rendered empty; it now redirects.
        return redirect(url_for('pages.notifications'))

    # ── Billing Management (off-platform billing workflow) ──

    @hr_dashboard_bp.route('/billing')
    def billing_overview():
        """Billing overview - order billing state tracked for external invoicing."""
        auth_check = require_hr_manager_access(cap='hr.billing')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomheden blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        import billing_service
        billing_filter = request.args.get('billing_status', '')
        dept_filter = request.args.get('department', '')
        date_from = request.args.get('from', '')
        date_to = request.args.get('to', '')
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            orders = billing_service.fetch_orders(
                cur, company_id=company['id'], billing_filter=billing_filter,
                department=dept_filter, date_from=date_from, date_to=date_to)
            summary = billing_service.summary(
                cur, company_id=company['id'], department=dept_filter,
                date_from=date_from, date_to=date_to)
            cur.execute("""
                SELECT DISTINCT department FROM company_users
                WHERE company_id = %s AND department IS NOT NULL
                ORDER BY department
            """, (company['id'],))
            departments = [r['department'] for r in cur.fetchall()]
            cur.close()
            can_edit = can('company.billing')
            return render_template('fm/billing.html',
                                   company=company, orders=orders, summary=summary,
                                   departments=departments, can_edit=can_edit,
                                   billing_filter=billing_filter, dept_filter=dept_filter,
                                   date_from=date_from, date_to=date_to, scope='company')
        except Exception as e:
            current_app.logger.error(f"Error loading billing: {e}")
            flash("Faktureringsoversigten kunne ikke indlæses. Prøv igen om lidt.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/billing/export.csv')
    def billing_export_csv():
        """CSV for reconciliation with the external accounting system."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        import billing_service
        from flask import Response
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        orders = billing_service.fetch_orders(
            cur, company_id=company['id'], billing_filter=request.args.get('billing_status', ''),
            department=request.args.get('department', ''), date_from=request.args.get('from', ''),
            date_to=request.args.get('to', ''), limit=5000)
        cur.close()
        body = billing_service.to_csv(orders, {company['id']: company.get('company_name')})
        return Response(body, mimetype='text/csv; charset=utf-8', headers={
            'Content-Disposition': 'attachment; filename="fakturering-%s.csv"' % date.today().isoformat()})

    @hr_dashboard_bp.route('/billing/summary')
    def billing_print_summary():
        """Printable summary per company/period (browser print -> PDF if wanted)."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        import billing_service
        date_from, date_to = request.args.get('from', ''), request.args.get('to', '')
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        summary = billing_service.summary(cur, company_id=company['id'], date_from=date_from, date_to=date_to)
        orders = billing_service.fetch_orders(cur, company_id=company['id'], date_from=date_from,
                                              date_to=date_to, limit=2000)
        cur.close()
        return render_template('fm/billing_summary.html', company=company, summary=summary,
                               orders=orders, date_from=date_from, date_to=date_to,
                               today=date.today().strftime('%d.%m.%Y'))

    @hr_dashboard_bp.route('/order/<order_id>/billing', methods=['POST'])
    def update_billing(order_id):
        """Update billing info on an order"""
        auth_check = require_hr_manager_access(as_json=True, cap='hr.billing')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404

        data = request.json or {}
        import order_service
        ctx = order_service.OrderContext.from_session(source='hr')
        ctx.company_id = company['id']
        billing_status = (data.get('billing_status') or '').strip()
        fields = dict(
            invoice_number=data.get('invoice_number') or None,
            invoice_date=data.get('invoice_date') or None,
            due_date=data.get('due_date') or None,
            payment_date=data.get('payment_date') or None,
            payment_reference=data.get('payment_reference') or None,
            payment_method=data.get('payment_method') or None,
            note=(data.get('billing_note') or data.get('note') or None),
        )
        if billing_status:
            result = order_service.set_billing_status(ctx, order_id, billing_status, **fields)
        else:
            result = order_service.update_billing_details(ctx, order_id, **fields)
        if not result.get('success'):
            code = 404 if result.get('error') == 'not_found' else 400
            return jsonify({'success': False, 'message': result.get('message') or 'Kunne ikke opdatere faktureringen.'}), code
        return jsonify({'success': True, 'message': 'Fakturering opdateret.',
                        'billing_status': result.get('billing_status')})

    @hr_dashboard_bp.route('/billing/bulk', methods=['POST'])
    def bulk_billing_update():
        """Bulk update billing status for multiple orders"""
        auth_check = require_hr_manager_access(as_json=True, cap='hr.billing')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomheden blev ikke fundet'}), 404

        data = request.json or {}
        order_ids = data.get('order_ids', [])
        billing_status = (data.get('billing_status') or '').strip()
        if not order_ids or not billing_status:
            return jsonify({'success': False, 'message': 'Vælg ordrer og en faktureringsstatus.'}), 400
        if len(order_ids) > 100:
            return jsonify({'success': False, 'message': 'Højst 100 ordrer ad gangen.'}), 400
        import order_service
        ctx = order_service.OrderContext.from_session(source='hr')
        ctx.company_id = company['id']
        result = order_service.bulk_set_billing_status(
            ctx, order_ids, billing_status,
            invoice_number=data.get('invoice_number') or None,
            invoice_date=data.get('invoice_date') or None,
            due_date=data.get('due_date') or None,
            payment_date=data.get('payment_date') or None,
            payment_reference=data.get('payment_reference') or None,
            note=data.get('note') or None,
        )
        failed = [r for r in result['results'] if not r.get('success')]
        msg = f"{result['done']} ordrer opdateret"
        if failed:
            msg += f", {len(failed)} kunne ikke opdateres ({failed[0].get('message') or 'se fejl'})"
        return jsonify({'success': result['done'] > 0, 'message': msg, 'updated': result['done'],
                        'failed': len(failed)})

    # ── Phase 5: HR Chatbot ──

    @hr_dashboard_bp.route('/chatbot')
    def hr_chatbot():
        """HR AI Assistant chatbot page"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedens oplysninger blev ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        return render_template('fm/chatbot.html', company=company)

    @hr_dashboard_bp.route('/chatbot/ask', methods=['POST'])
    def hr_chatbot_ask():
        """HR chatbot SSE endpoint"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"error": "Ikke logget ind"}), 401
        company = get_company_context()
        if not company:
            return jsonify({"error": "Ingen virksomhed"}), 400

        data = request.json or {}
        user_query = (data.get('query') or '').strip()
        if not user_query:
            return jsonify({"error": "Tom besked"}), 400
        if len(user_query) > 5000:
            return jsonify(error='Beskeden må højst være 5000 tegn.'), 400
        import rate_limit
        if not rate_limit.ai_turn_allowed("user:%s" % session.get('user')):
            return jsonify({"error": rate_limit.AI_TURN_MESSAGE, "rate_limited": True,
                            "answers": [{"type": "text", "content": rate_limit.AI_TURN_MESSAGE}]}), 429

        # Ensure company context is in session for hr_tools
        session['company_name'] = company.get('company_name', '')

        # The embedded panel posts the HR page it is rendered on (active_hr_page).
        # Whitelisted against the canonical destination map so only a known page id
        # can ever reach the prompt/selector.
        page = (data.get('page') or '').strip()
        try:
            from app1.sse_events import HR_DESTINATIONS
            if page not in HR_DESTINATIONS:
                page = ''
        except Exception:
            page = ''

        import credit_service
        paused = credit_service.guard(company_id=company['id'], username=session.get('user'))
        if paused:
            return jsonify({"error": paused, "answers": [{"type": "text", "content": paused}],
                            "credits_paused": True}), 402

        from hr_agent import handle_hr_ask
        from conversation_tokens import read
        token = data.get('conversation_token')
        sid = read(token, 'hr') if token else None
        if token and not sid:
            return jsonify(error='Åbn samtalen igen i den aktuelle virksomhed.'), 409
        import ai_operations
        from ai_entity_context import hr_context
        entity_context = hr_context(data.get('context'))
        return ai_operations.run(lambda: handle_hr_ask(user_query, session, page=page, conversation_id=sid, entity_context=entity_context),
                                 scope='hr', sid=sid, request_id=data.get('request_id'), payload=data)

    @hr_dashboard_bp.route('/chatbot/reset', methods=['POST'])
    def hr_chatbot_reset():
        """Reset the HR chatbot session memory"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"error": "Ikke logget ind"}), 401
        import hr_conversations
        sid = hr_conversations.start_new(session, session.get('user'))
        return jsonify({"success": True, "session_id": sid, "conversation_token": __import__("conversation_tokens").mint(sid, "hr")})

    @hr_dashboard_bp.route('/chatbot/history')
    def hr_chatbot_history():
        """The current HR conversation + the user's past ones (panel restore, full page list)."""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"error": "Ikke logget ind"}), 401
        import hr_conversations
        username = session.get('user')
        sid = hr_conversations.resolve_sid(session, username)
        return jsonify({
            "session_id": sid, "conversation_token": __import__("conversation_tokens").mint(sid, "hr"),
            "messages": hr_conversations.load(username, sid),
            "sessions": hr_conversations.list_sessions(username),
        })

    @hr_dashboard_bp.route('/chatbot/open', methods=['POST'])
    def hr_chatbot_open():
        """Continue one of the user's own past HR conversations."""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"error": "Ikke logget ind"}), 401
        import hr_conversations
        sid = ((request.get_json(silent=True) or {}).get('session_id') or '').strip()
        messages = hr_conversations.open_session(session.get('user'), sid)
        if messages is None:
            return jsonify({"error": "Samtalen blev ikke fundet."}), 404
        session['hr_chat_session_id'] = sid
        return jsonify({"session_id": sid, "messages": messages, "conversation_token": __import__("conversation_tokens").mint(sid, "hr")})

    @hr_dashboard_bp.route('/chatbot/sessions')
    def chatbot_sessions():
        """List all chatbot sessions for the company"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT 
                    ci.session_id, ci.username,
                    cu.department,
                    MIN(ci.created_at) as started_at,
                    MAX(ci.created_at) as last_activity,
                    COUNT(*) as message_count,
                    COALESCE(AVG(ci.interaction_quality_score), 0) as avg_quality
                FROM chatbot_interactions ci
                LEFT JOIN users u ON ci.username = u.username
                LEFT JOIN company_users cu ON u.id = cu.user_id AND cu.company_id = ci.company_id
                WHERE ci.company_id = %s
                GROUP BY ci.session_id, ci.username, cu.department
                ORDER BY last_activity DESC
                LIMIT 100
            """, (company['id'],))
            sessions = cur.fetchall()
            cur.close()
            return render_template('fm/chatbot_sessions.html', 
                                 company=company, sessions=sessions,
                                 active_hr_page='analytics')
        except Exception as e:
            current_app.logger.error(f"Error loading chatbot sessions: {e}")
            flash("Fejl ved indlæsning af samtaler.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/chatbot/session/<session_id>')
    def chatbot_session_detail(session_id):
        """View transcript for a specific chatbot session"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            # Verify session belongs to company
            cur.execute("""
                SELECT ci.*, u.id as user_id 
                FROM chatbot_interactions ci
                LEFT JOIN users u ON ci.username = u.username
                WHERE ci.session_id = %s AND ci.company_id = %s
                ORDER BY ci.created_at ASC
            """, (session_id, company['id']))
            interactions = cur.fetchall()
            
            if not interactions:
                flash("Samtale ikke fundet eller ingen adgang.", "warning")
                cur.close()
                return redirect(url_for('hr_dashboard.chatbot_sessions'))
            
            username = interactions[0]['username']
            user_id = interactions[0]['user_id']
            
            cur.close()
            return render_template('fm/chatbot_session_detail.html',
                                 company=company, session_id=session_id,
                                 interactions=interactions, username=username,
                                 user_id=user_id, active_hr_page='analytics')
        except Exception as e:
            current_app.logger.error(f"Error loading session detail: {e}")
            flash("Fejl ved indlæsning af samtale-detaljer.", "danger")
            return redirect(url_for('hr_dashboard.chatbot_sessions'))

    # ── Phase 5.3: Proactive Notifications ──

    @hr_dashboard_bp.route('/notifications/proactive')
    def proactive_notifications():
        """Get proactive notification alerts for HR"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"error": "Ikke logget ind"}), 401
        company = get_company_context()
        if not company:
            return jsonify({"alerts": []})

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            alerts = []

            # Pending approvals
            cur.execute("""
                SELECT COUNT(*) as cnt FROM order_approvals
                WHERE company_id = %s AND status = 'pending'
            """, (company['id'],))
            pending = cur.fetchone()['cnt']
            if pending > 0:
                alerts.append({
                    "type": "approval",
                    "icon": "fa-clipboard-check",
                    "color": "danger",
                    "title": f"{pending} ventende godkendelser",
                    "message": "Kursusbestillinger venter paa din godkendelse.",
                    "action_url": url_for('hr_dashboard.pending_approvals'),
                    "priority": 1
                })

            # Budget alerts (>80%)
            cur.execute("""
                SELECT department, ROUND(spent / NULLIF(annual_budget, 0) * 100, 1) as pct
                FROM department_budgets
                WHERE company_id = %s AND annual_budget > 0
                AND spent / annual_budget > 0.8
            """, (company['id'],))
            for b in cur.fetchall():
                alerts.append({
                    "type": "budget",
                    "icon": "fa-wallet",
                    "color": "warning",
                    "title": f"{b['department']}: {b['pct']}% budget brugt",
                    "message": "Afdelingens uddannelsesbudget er næsten opbrugt.",
                    "action_url": url_for('hr_dashboard.department_budgets'),
                    "priority": 2
                })

            # Employees inactive 30+ days
            cur.execute("""
                SELECT COUNT(*) as cnt FROM company_users
                WHERE company_id = %s AND status = 'active'
                AND (last_login IS NULL OR last_login < DATE_SUB(NOW(), INTERVAL 30 DAY))
            """, (company['id'],))
            inactive = cur.fetchone()['cnt']
            if inactive > 0:
                alerts.append({
                    "type": "inactive",
                    "icon": "fa-user-clock",
                    "color": "info",
                    "title": f"{inactive} inaktive medarbejdere",
                    "message": "Medarbejdere der ikke har brugt platformen i 30+ dage.",
                    "action_url": url_for('companies.employees'),
                    "priority": 3
                })

            # Upcoming course deadlines (courses starting within 7 days)
            cur.execute("""
                SELECT COUNT(*) as cnt FROM course_orders
                WHERE company_id = %s AND status IN ('booked', 'confirmed', 'processing')
                AND started_at IS NOT NULL AND started_at BETWEEN NOW() AND DATE_ADD(NOW(), INTERVAL 7 DAY)
            """, (company['id'],))
            upcoming = cur.fetchone()['cnt']
            if upcoming > 0:
                alerts.append({
                    "type": "upcoming",
                    "icon": "fa-calendar-alt",
                    "color": "primary",
                    "title": f"{upcoming} kurser starter inden 7 dage",
                    "message": "Husk at informere medarbejderne.",
                    "action_url": url_for('hr_dashboard.dashboard'),
                    "priority": 2
                })

            # Unread company notifications
            username = session.get('user')
            if username:
                from notification_service import unread_count as _unread_count
                unread = _unread_count(cur, username)
                if unread > 0:
                    alerts.append({
                        "type": "notification",
                        "icon": "fa-bell",
                        "color": "secondary",
                        "title": f"{unread} ulæste notifikationer",
                        "message": "Du har ulæste beskeder.",
                        "action_url": url_for('pages.notifications'),
                        "priority": 4
                    })

            cur.close()
            alerts.sort(key=lambda a: a['priority'])
            return jsonify({"alerts": alerts})

        except Exception as e:
            current_app.logger.error(f"Error loading proactive notifications: {e}")
            return jsonify({"alerts": []})

    # ── Department Management ──

    @hr_dashboard_bp.route('/departments')
    def departments():
        """Department management page"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('dashboard.dashboard'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT cd.*,
                       COUNT(DISTINCT cu.id) as employee_count,
                       cd.learning_budget_per_employee
                FROM company_departments cd
                LEFT JOIN company_users cu ON cu.company_id = cd.company_id
                    AND cu.department = cd.department_name AND cu.status = 'active'
                WHERE cd.company_id = %s AND cd.department_name IS NOT NULL AND cd.department_name != ''
                GROUP BY cd.id
                ORDER BY cd.department_name
            """, (company['id'],))
            departments_list = cur.fetchall()
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error loading departments: {e}")
            departments_list = []

        return render_template('fm/departments.html',
                               company=company,
                               departments=departments_list,
                               active_hr_page='departments')

    @hr_dashboard_bp.route('/departments/add', methods=['POST'])
    def add_department():
        """Add a new department"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            return jsonify({"success": False, "message": "Virksomhed ikke fundet"}), 400

        name = request.form.get('department_name', '').strip()
        code = request.form.get('department_code', '').strip()
        description = request.form.get('description', '').strip()
        budget = request.form.get('learning_budget_per_employee', '0').strip()

        # Auto-generate a unique department_code if none provided,
        # because a unique constraint on (company_id, department_code) exists in the DB
        if not code:
            import hashlib
            code = 'D-' + hashlib.md5(name.encode()).hexdigest()[:6].upper()
        if not name:
            flash("Afdelingsnavn er påkrævet.", "danger")
            return redirect(url_for('hr_dashboard.departments'))

        try:
            budget_val = float(budget) if budget else 0
        except ValueError:
            budget_val = 0

        try:
            cur = current_app.mysql.connection.cursor()
            
            # Check if this department already exists for THIS company
            cur.execute("""
                SELECT id FROM company_departments
                WHERE company_id = %s AND department_name = %s
            """, (company['id'], name))
            if cur.fetchone():
                flash(f"Afdelingen '{name}' eksisterer allerede i denne virksomhed.", "warning")
            else:
                cur.execute("""
                    INSERT INTO company_departments
                        (company_id, department_name, department_code, description, learning_budget_per_employee)
                    VALUES (%s, %s, %s, %s, %s)
                """, (company['id'], name, code, description or None, budget_val))
                import department_service
                department_service.sync_budget_from_per_employee(cur, company['id'], name, budget_val)
                current_app.mysql.connection.commit()
                flash(f"Afdelingen '{name}' er oprettet.", "success")
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error adding department: {e}")
            # If it's a duplicate entry error even after our check, log it specifically
            if hasattr(e, 'args') and e.args and e.args[0] == 1062:
                current_app.logger.error(f"Duplicate entry error details: {e}")
            flash("Fejl ved oprettelse af afdeling.", "danger")

        return redirect(url_for('hr_dashboard.departments'))

    @hr_dashboard_bp.route('/departments/<int:dept_id>/edit', methods=['POST'])
    def edit_department(dept_id):
        """Edit an existing department"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            return jsonify({"success": False, "message": "Virksomhed ikke fundet"}), 400

        name = request.form.get('department_name', '').strip()
        code = request.form.get('department_code', '').strip()
        description = request.form.get('description', '').strip()
        budget = request.form.get('learning_budget_per_employee', '0').strip()

        if not name:
            flash("Afdelingsnavn er påkrævet.", "danger")
            return redirect(url_for('hr_dashboard.departments'))

        # Auto-generate code if empty (unique constraint requires non-empty)
        if not code:
            import hashlib
            code = 'D-' + hashlib.md5(name.encode()).hexdigest()[:6].upper()

        try:
            budget_val = float(budget) if budget else 0
        except ValueError:
            budget_val = 0

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            # Get old name for updating employees
            cur.execute("SELECT department_name FROM company_departments WHERE id = %s AND company_id = %s",
                        (dept_id, company['id']))
            old = cur.fetchone()
            if not old:
                flash("Afdeling ikke fundet.", "danger")
                cur.close()
                return redirect(url_for('hr_dashboard.departments'))

            old_name = old['department_name']

            cur.execute("""
                UPDATE company_departments
                SET department_name = %s, department_code = %s, description = %s, learning_budget_per_employee = %s
                WHERE id = %s AND company_id = %s
            """, (name, code, description or None, budget_val, dept_id, company['id']))

            # A rename cascades to employees, budgets, policies, skill targets,
            # compliance requirements and orders (N-3.5); the per-employee budget
            # feeds department_budgets instead of sitting unused.
            import department_service
            if old_name != name:
                department_service.rename_department(cur, company['id'], old_name, name)
            department_service.sync_budget_from_per_employee(cur, company['id'], name, budget_val)

            current_app.mysql.connection.commit()
            cur.close()
            flash(f"Afdelingen '{name}' er opdateret.", "success")
        except Exception as e:
            current_app.logger.error(f"Error editing department: {e}")
            flash("Fejl ved opdatering af afdeling.", "danger")

        return redirect(url_for('hr_dashboard.departments'))

    @hr_dashboard_bp.route('/departments/<int:dept_id>/delete', methods=['POST'])
    def delete_department(dept_id):
        """Delete a department"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            return jsonify({"success": False, "message": "Virksomhed ikke fundet"}), 400

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            # Check employee count
            cur.execute("""
                SELECT cd.department_name, COUNT(cu.id) as emp_count
                FROM company_departments cd
                LEFT JOIN company_users cu ON cu.company_id = cd.company_id AND cu.department = cd.department_name AND cu.status = 'active'
                WHERE cd.id = %s AND cd.company_id = %s
                GROUP BY cd.id
            """, (dept_id, company['id']))
            dept = cur.fetchone()

            if not dept:
                flash("Afdeling ikke fundet.", "danger")
                cur.close()
                return redirect(url_for('hr_dashboard.departments'))

            if dept['emp_count'] > 0:
                flash(f"Kan ikke slette '{dept['department_name']}' — der er {dept['emp_count']} medarbejdere tilknyttet. Flyt dem foerst.", "warning")
                cur.close()
                return redirect(url_for('hr_dashboard.departments'))

            cur.execute("DELETE FROM company_departments WHERE id = %s AND company_id = %s", (dept_id, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            flash(f"Afdelingen '{dept['department_name']}' er slettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Error deleting department: {e}")
            flash("Fejl ved sletning af afdeling.", "danger")

        return redirect(url_for('hr_dashboard.departments'))

    # ── Phase 3.4: Department Head View ──

    @hr_dashboard_bp.route('/my-department')
    def my_department():
        """Merged into "Mit team" (N-3.5): redirect to the department view."""
        if 'user' not in session:
            flash("Log ind for at se din afdeling.", "danger")
            return redirect(url_for('auth.login'))
        return redirect(url_for('hr_dashboard.team_cockpit', scope='department'))

    # ── Learning Paths Management ──
    @hr_dashboard_bp.route('/learning-paths')
    def learning_paths():
        # S-1.5: lists every colleague (names, departments) for the assignment
        # dropdown, so it is HR-only. Previously any company member got in.
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company_id = session['company_id']
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # All learning paths for this company
            cur.execute("""
                SELECT lp.*,
                    COUNT(DISTINCT elp.user_id) as enrolled_count,
                    COUNT(DISTINCT CASE WHEN elp.completed_at IS NOT NULL THEN elp.user_id END) as completed_count,
                    COALESCE(AVG(elp.progress_percentage), 0) as avg_progress
                FROM learning_paths lp
                LEFT JOIN employee_learning_progress elp ON lp.id = elp.learning_path_id
                WHERE lp.company_id = %s
                GROUP BY lp.id
                ORDER BY lp.created_at DESC
            """, (company_id,))
            paths = cur.fetchall()

            # Employees for assignment dropdown
            cur.execute("""
                SELECT cu.user_id, cu.username, cu.full_name, cu.department
                FROM company_users cu
                WHERE cu.company_id = %s AND cu.status = 'active'
                ORDER BY cu.department, cu.username
            """, (company_id,))
            employees = cur.fetchall()

            # Departments for bulk assignment
            cur.execute("""
                SELECT DISTINCT department FROM company_users
                WHERE company_id = %s AND department IS NOT NULL AND department != ''
                ORDER BY department
            """, (company_id,))
            departments = [r['department'] for r in cur.fetchall()]

            # Detailed enrollment per path. elp.id + elp.due_date are selected so
            # the template can offer an add-to-calendar (.ics) link on rows that
            # carry a deadline (deadline_ics reads employee_learning_progress.id).
            cur.execute("""
                SELECT elp.id, elp.learning_path_id, elp.user_id,
                    cu.username, cu.full_name, cu.department,
                    elp.progress_percentage, elp.status, elp.started_at,
                    elp.completed_at, elp.due_date
                FROM employee_learning_progress elp
                JOIN company_users cu ON elp.user_id = cu.user_id AND elp.company_id = cu.company_id
                WHERE elp.company_id = %s AND elp.learning_path_id IS NOT NULL
                ORDER BY elp.learning_path_id, cu.username
            """, (company_id,))
            enrollments_raw = cur.fetchall()

            # Group enrollments by path id
            enrollments = defaultdict(list)
            for e in enrollments_raw:
                enrollments[e['learning_path_id']].append(e)

            import learning_path_service
            path_steps = {p['id']: learning_path_service.get_steps(cur, company_id, p['id']) for p in paths}

            # Steps that could not be ordered or whose order was cancelled/rejected: HR retries or skips them.
            failed_steps = defaultdict(list)
            try:
                cur.execute("""
                    SELECT s.id, s.progress_id, s.title, s.last_error, s.order_id
                    FROM learning_assignment_steps s
                    WHERE s.company_id = %s AND s.status = 'failed'
                    ORDER BY s.progress_id, s.position
                """, (company_id,))
                for s in cur.fetchall() or []:
                    failed_steps[s['progress_id']].append(s)
            except Exception as step_err:
                current_app.logger.warning(f"Failed path steps lookup: {step_err}")
            cur.close()
            return render_template('fm/learning_paths.html',
                                   path_steps=path_steps,
                                   failed_steps=failed_steps,
                                   paths=paths,
                                   employees=employees,
                                   departments=departments,
                                   enrollments=enrollments,
                                   active_hr_page='learning_paths')
        except Exception as e:
            current_app.logger.error(f"Learning paths error: {e}")
            flash("Fejl ved indlæsning af læringsforløb.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

    @hr_dashboard_bp.route('/learning-paths/create', methods=['POST'])
    def create_learning_path():
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        company_id = session['company_id']
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at oprette læringsforløb.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))

        path_name = request.form.get('path_name', '').strip()
        path_category = request.form.get('path_category', '').strip()
        difficulty_level = request.form.get('difficulty_level', 'beginner')

        if not path_name:
            flash("Navn paa læringsforløb er påkrævet.", "warning")
            return redirect(url_for('hr_dashboard.learning_paths'))

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                INSERT INTO learning_paths (company_id, path_name, path_category, difficulty_level)
                VALUES (%s, %s, %s, %s)
            """, (company_id, path_name, path_category, difficulty_level))
            current_app.mysql.connection.commit()
            cur.close()
            flash(f"Læringsforløb '{path_name}' oprettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Create learning path error: {e}")
            flash("Fejl ved oprettelse af læringsforløb.", "danger")
        return redirect(url_for('hr_dashboard.learning_paths'))

    def _path_assignment_targets(cur, company_id, values):
        """Who a path assignment form is about: one person, a whole department or a hand-picked list.
        ``values`` is ``request.values`` (query string for the GET-able review, form for the rest)."""
        assign_type = values.get('assign_type', 'individual')
        if assign_type == 'department':
            cur.execute("""
                SELECT user_id FROM company_users
                WHERE company_id = %s AND department = %s AND status = 'active'
            """, (company_id, values.get('department', '')))
            return [r['user_id'] for r in cur.fetchall()]
        if assign_type == 'selected':
            ids = []
            for raw in values.getlist('employee_ids[]') + values.getlist('employee_ids'):
                try:
                    ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            return list(dict.fromkeys(ids))
        try:
            return [int(values.get('user_id'))] if values.get('user_id') else []
        except (TypeError, ValueError):
            return []

    def _path_review_args(values):
        """The assignment inputs as query arguments, to send HR back to the review page."""
        args = {k: values.get(k) for k in ('assign_type', 'user_id', 'department', 'due_date') if values.get(k)}
        ids = values.getlist('employee_ids[]') + values.getlist('employee_ids')
        if ids:
            args['employee_ids'] = ids
        return args

    def _render_path_review(path_id, values):
        """Compute and show what assigning a path would do. Writes nothing."""
        company_id = session['company_id']
        import learning_path_service
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        try:
            user_ids = _path_assignment_targets(cur, company_id, values)
            if not user_ids:
                flash("Ingen medarbejdere valgt.", "warning")
                return redirect(url_for('hr_dashboard.learning_paths'))
            review = learning_path_service.preview_path_assignment(cur, company_id, path_id, user_ids)
        finally:
            cur.close()
        if review is None:
            flash("Læringsforløbet blev ikke fundet.", "warning")
            return redirect(url_for('hr_dashboard.learning_paths'))
        form = {'assign_type': values.get('assign_type', 'individual'), 'user_id': values.get('user_id'),
                'department': values.get('department'), 'due_date': values.get('due_date'),
                'employee_ids': values.getlist('employee_ids[]') + values.getlist('employee_ids')}
        return render_template('fm/path_assignment_review.html', review=review, form=form)

    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/tildel/gennemse', methods=['GET', 'POST'])
    def learning_path_assignment_review(path_id):
        """Step one of assigning a path: every order, the cost and each department's budget before
        and after. A GET (or POST) that never creates anything; "Bekræft og tildel" posts to the assign route."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at tildele læringsforløb.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        return _render_path_review(path_id, request.values)

    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/assign', methods=['POST'])
    def assign_learning_path(path_id):
        """Step two: create the assignment, but only for a review the caller has seen. The confirm
        form carries the path version and the total it showed; if either changed meanwhile, or a
        department would exceed its budget without being acknowledged, HR is sent back to the review."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        company_id = session['company_id']
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at tildele læringsforløb.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))

        def back():
            return redirect(url_for('hr_dashboard.learning_path_assignment_review', path_id=path_id,
                                    **_path_review_args(request.form)))

        due_date = request.form.get('due_date') or None
        try:
            import learning_path_service
            import order_service
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            user_ids = _path_assignment_targets(cur, company_id, request.form)
            if not user_ids:
                cur.close()
                flash("Ingen medarbejdere valgt.", "warning")
                return redirect(url_for('hr_dashboard.learning_paths'))

            expected_version = request.form.get('expected_version')
            expected_total = request.form.get('expected_total')
            if expected_version is None or expected_total is None:
                cur.close()
                flash("Gennemse omkostninger og budget, før du tildeler forløbet.", "warning")
                return back()
            review = learning_path_service.preview_path_assignment(cur, company_id, path_id, user_ids)
            if review is None:
                cur.close()
                flash("Læringsforløbet blev ikke fundet.", "warning")
                return redirect(url_for('hr_dashboard.learning_paths'))
            try:
                stale = (int(expected_version) != review['path']['version']
                         or abs(float(expected_total) - review['total_now']) > 0.005)
            except (TypeError, ValueError):
                stale = True
            if stale:
                cur.close()
                flash("Forløbet, priserne eller deltagerne er ændret, siden du gennemså tildelingen. Gennemse den igen.", "warning")
                return back()
            if review['blocked']:
                cur.close()
                flash("Tildelingen kan ikke gennemføres. Se det markerede på siden.", "warning")
                return back()
            if review['over_budget'] and not request.form.get('accept_over_budget'):
                cur.close()
                flash("En afdeling overskrider budgettet. Bekræft, at overskydende bestillinger sendes til godkendelse.", "warning")
                return back()

            ctx = order_service.OrderContext.from_session(source='hr')
            ctx.company_id = company_id
            res = learning_path_service.assign_path(cur, ctx, company_id, path_id, user_ids,
                                                    due_date=due_date, sender_id=session.get('user_id'),
                                                    expected_version=expected_version, expected_total=expected_total,
                                                    accept_over_budget=bool(request.form.get('accept_over_budget')), require_review=True)
            assigned = res['assigned']

            current_app.mysql.connection.commit()
            cur.close()
            if not assigned and res.get('message'):
                flash(res['message'], "warning")
                return back()
            pending = sum(1 for r in res.get('results') or [] if r.get('needs_approval'))
            msg = f"{assigned} medarbejder(e) tildelt."
            if res['orders']:
                msg += f" {res['orders'] - pending} kurser er bestilt og godkendt."
            if pending:
                msg += f" {pending} afventer godkendelse, fordi afdelingens budget ikke rækker."
            if res['order_failures']:
                msg += f" {res['order_failures']} bestillinger kunne ikke oprettes."
            flash(msg, "success")
        except Exception as e:
            current_app.logger.error(f"Assign learning path error: {e}")
            flash("Tildelingen mislykkedes. Prøv igen om lidt.", "danger")
        return redirect(url_for('hr_dashboard.learning_paths'))

    @hr_dashboard_bp.route('/learning-paths/catalog-search')
    def learning_path_catalog_search():
        """JSON for the step editor's course picker: the catalogue plus this company's internal
        courses (labelled ``internal``). Company-scoped and limited to people who edit paths."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        if not can('company.learning_paths'):
            return jsonify({'error': 'Du har ikke rettigheder til at redigere forløb.'}), 403
        import learning_path_service
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        try:
            results = learning_path_service.search_catalog(cur, session['company_id'], request.args.get('q', ''))
        finally:
            cur.close()
        return jsonify({'results': results})

    def _step_rows(company_id, steps, errors=None):
        """Editor rows for stored or posted steps: the real course next to HR's optional label."""
        import learning_path_service
        rows = []
        for i, s in enumerate(steps):
            handle = (s.get('course_handle') or '').strip()
            is_course = (s.get('step_type') == 'catalog') or bool(handle)
            info = learning_path_service.describe_course(handle, company_id) if handle else None
            label = (s.get('title') or '').strip()
            if info and label == info['title']:
                label = ''
            rows.append({'step_type': 'catalog' if is_course else 'info', 'course_handle': handle,
                         'info': info, 'label': label if is_course else '',
                         'title': '' if is_course else (s.get('title') or ''),
                         'error': (errors or {}).get(i)})
        return rows

    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/trin', methods=['GET', 'POST'])
    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/steps', methods=['POST'])
    def learning_path_steps(path_id):
        """The step editor of one path. Steps are picked from the catalogue (structured fields
        ``step_type[]``/``course_handle[]``/``title[]``); a hidden text field is the no-JS
        fallback (one line per step). A rejected save re-renders the editor with everything HR
        entered and an inline message on each bad row; a good save creates a new version."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        if not can('company.learning_paths'):
            flash("Kun HR-ledere kan redigere forløbets trin.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        import learning_path_service
        company_id = session['company_id']
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        try:
            cur.execute("SELECT * FROM learning_paths WHERE id = %s AND company_id = %s", (path_id, company_id))
            path = cur.fetchone()
            if not path:
                flash("Læringsforløbet blev ikke fundet.", "warning")
                return redirect(url_for('hr_dashboard.learning_paths'))
            ctx = {'path': path, 'note': '', 'text_fallback': '', 'errors': {}, 'active_hr_page': 'learning_paths',
                   'ordering_mode': learning_path_service.normalize_mode(path.get('ordering_mode'))}
            if request.method == 'POST':
                if 'step_type[]' in request.form:
                    posted = learning_path_service.steps_from_form(request.form.getlist)
                else:
                    ctx['text_fallback'] = request.form.get('steps') or ''
                    posted = learning_path_service.steps_from_text(ctx['text_fallback'])
                ctx['note'] = (request.form.get('note') or '').strip()
                ctx['ordering_mode'] = learning_path_service.normalize_mode(request.form.get('ordering_mode') or ctx['ordering_mode'])
                res = learning_path_service.save_steps(cur, company_id, path_id, posted,
                                                       actor_user_id=session.get('user_id'),
                                                       note=ctx['note'] or None, ordering_mode=ctx['ordering_mode'])
                if res.get('success'):
                    conn.commit()
                    flash(f"Trin gemt (version {res['version']}).", "success")
                    return redirect(url_for('hr_dashboard.learning_paths'))
                conn.rollback()
                ctx['errors'] = res.get('errors') or {}
                if not ctx['errors']:
                    flash(res.get('message', 'Trinene kunne ikke gemmes.'), "danger")
                ctx['rows'] = _step_rows(company_id, posted, ctx['errors'])
                return render_template('fm/learning_path_steps.html', **ctx)
            ctx['rows'] = _step_rows(company_id, learning_path_service.get_steps(cur, company_id, path_id))
            return render_template('fm/learning_path_steps.html', **ctx)
        finally:
            cur.close()

    @hr_dashboard_bp.route('/learning-paths/steps/<int:step_id>/retry', methods=['POST'])
    def retry_learning_path_step(step_id):
        """HR orders a failed path step again (a cancelled/rejected order, or one that could not be created)."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at bestille kurser i forløb.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        import learning_path_service
        import order_service
        ctx = order_service.OrderContext.from_session(source='hr')
        result = learning_path_service.hr_retry_step(ctx, step_id, session_id=request.form.get('session_id') or None)
        flash(result.get('message') or ("Kurset er bestilt og godkendt." if result.get('success') else "Kurset kunne ikke bestilles."),
              "success" if result.get('success') else "warning")
        return redirect(url_for('hr_dashboard.learning_paths'))

    @hr_dashboard_bp.route('/learning-paths/steps/<int:step_id>/skip', methods=['POST'])
    def skip_learning_path_step(step_id):
        """HR skips a failed path step so the path (and the next course of a sequential path) can move on."""
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at springe trin over.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        import learning_path_service
        import order_service
        ctx = order_service.OrderContext.from_session(source='hr')
        result = learning_path_service.hr_skip_step(ctx, step_id, note=(request.form.get('note') or '').strip())
        flash(result.get('message') or "Trinnet kunne ikke springes over.", "success" if result.get('success') else "warning")
        return redirect(url_for('hr_dashboard.learning_paths'))

    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/toggle', methods=['POST'])
    def toggle_learning_path(path_id):
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        company_id = session['company_id']
        if not can('company.learning_paths'):
            flash("Du har ikke rettigheder.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                UPDATE learning_paths SET is_active = NOT is_active
                WHERE id = %s AND company_id = %s
            """, (path_id, company_id))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Læringsforløb status opdateret.", "success")
        except Exception as e:
            current_app.logger.error(f"Toggle learning path error: {e}")
            flash("Fejl ved opdatering.", "danger")
        return redirect(url_for('hr_dashboard.learning_paths'))

    @hr_dashboard_bp.route('/learning-paths/<int:path_id>/delete', methods=['POST'])
    def delete_learning_path(path_id):
        if 'company_id' not in session:
            return jsonify({'error': 'Ikke logget ind'}), 401
        company_id = session['company_id']
        if not can('company.learning_paths'):
            flash("Du har ikke rettigheder.", "danger")
            return redirect(url_for('hr_dashboard.learning_paths'))
        try:
            cur = current_app.mysql.connection.cursor()
            # Remove enrollments first
            cur.execute("""
                DELETE FROM employee_learning_progress
                WHERE learning_path_id = %s AND company_id = %s
            """, (path_id, company_id))
            cur.execute("""
                DELETE FROM learning_paths
                WHERE id = %s AND company_id = %s
            """, (path_id, company_id))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Læringsforløb slettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Delete learning path error: {e}")
            flash("Fejl ved sletning.", "danger")
        return redirect(url_for('hr_dashboard.learning_paths'))

    # ══════════════════════════════════════════════════════════
    # ── Internal Courses Management ──
    # ══════════════════════════════════════════════════════════

    @hr_dashboard_bp.route('/courses')
    def internal_courses():
        """Manage internal company courses"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        # Filters
        category_filter = request.args.get('category', '')
        status_filter = request.args.get('status', '')
        search_q = request.args.get('q', '').strip()

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            where = ["cc.company_id = %s"]
            params = [company['id']]

            if category_filter:
                where.append("cc.category = %s")
                params.append(category_filter)
            if status_filter == 'active':
                where.append("cc.is_active = 1")
            elif status_filter == 'inactive':
                where.append("cc.is_active = 0")
            if search_q:
                where.append("(cc.title LIKE %s OR cc.description LIKE %s OR cc.tags LIKE %s)")
                params.extend([f'%{search_q}%'] * 3)

            cur.execute(f"""
                SELECT cc.*,
                       (SELECT COUNT(*) FROM course_orders co
                        WHERE co.internal_course_id = cc.id AND co.company_id = cc.company_id) as enrollment_count
                FROM company_courses cc
                WHERE {' AND '.join(where)}
                ORDER BY cc.created_at DESC
            """, tuple(params))
            courses = cur.fetchall()

            # Get unique categories for filter
            cur.execute("""
                SELECT DISTINCT category FROM company_courses
                WHERE company_id = %s AND category IS NOT NULL AND category != ''
                ORDER BY category
            """, (company['id'],))
            categories = [r['category'] for r in cur.fetchall()]

            # Stats
            cur.execute("""
                SELECT
                    COUNT(*) as total,
                    SUM(is_active) as active,
                    SUM(is_mandatory) as mandatory,
                    COUNT(DISTINCT category) as categories
                FROM company_courses WHERE company_id = %s
            """, (company['id'],))
            stats = cur.fetchone()

            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error loading internal courses: {e}")
            courses, categories, stats = [], [], {'total': 0, 'active': 0, 'mandatory': 0, 'categories': 0}

        return render_template('fm/internal_courses.html',
                               company=company,
                               courses=courses,
                               categories=categories,
                               stats=stats,
                               active_hr_page='courses')

    @hr_dashboard_bp.route('/courses/add', methods=['GET', 'POST'])
    def add_internal_course():
        """Add a new internal course"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        if request.method == 'POST':
            try:
                cur = current_app.mysql.connection.cursor()
                cur.execute("""
                    INSERT INTO company_courses
                        (company_id, title, description, category, tags, course_type, format,
                         duration_hours, price, instructor, location, max_participants,
                         department, skill_tags, difficulty_level, is_mandatory, is_active,
                         external_url, created_by)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (
                    company['id'],
                    request.form.get('title', '').strip(),
                    request.form.get('description', '').strip(),
                    request.form.get('category', '').strip(),
                    request.form.get('tags', '').strip(),
                    request.form.get('course_type', 'internal'),
                    request.form.get('format', 'classroom'),
                    float(request.form.get('duration_hours', 0) or 0),
                    float(request.form.get('price', 0) or 0),
                    request.form.get('instructor', '').strip(),
                    request.form.get('location', '').strip(),
                    int(request.form.get('max_participants', 0) or 0) or None,
                    request.form.get('department', '').strip() or None,
                    request.form.get('skill_tags', '').strip(),
                    request.form.get('difficulty_level', 'beginner'),
                    1 if request.form.get('is_mandatory') else 0,
                    1 if request.form.get('is_active') == '1' else 0,
                    request.form.get('external_url', '').strip() or None,
                    session.get('user_id')
                ))
                current_app.mysql.connection.commit()
                cur.close()
                flash("Internt kursus oprettet.", "success")
                return redirect(url_for('hr_dashboard.internal_courses'))
            except Exception as e:
                current_app.logger.error(f"Error adding internal course: {e}")
                flash("Fejl ved oprettelse af kursus.", "danger")

        # GET: load departments for dropdown
        departments = []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("SELECT department_name FROM company_departments WHERE company_id = %s ORDER BY department_name",
                        (company['id'],))
            departments = [r['department_name'] for r in cur.fetchall()]
            cur.close()
        except Exception:
            pass

        return render_template('fm/course_form.html',
                               company=company, course=None, departments=departments,
                               active_hr_page='courses')

    @hr_dashboard_bp.route('/courses/<int:course_id>/edit', methods=['GET', 'POST'])
    def edit_internal_course(course_id):
        """Edit an internal course"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("SELECT * FROM company_courses WHERE id = %s AND company_id = %s",
                        (course_id, company['id']))
            course = cur.fetchone()
            cur.close()
            if not course:
                flash("Kursus ikke fundet.", "danger")
                return redirect(url_for('hr_dashboard.internal_courses'))
        except Exception as e:
            current_app.logger.error(f"Error loading course: {e}")
            flash("Fejl ved indlæsning af kursus.", "danger")
            return redirect(url_for('hr_dashboard.internal_courses'))

        if request.method == 'POST':
            try:
                cur = current_app.mysql.connection.cursor()
                cur.execute("""
                    UPDATE company_courses SET
                        title=%s, description=%s, category=%s, tags=%s, course_type=%s, format=%s,
                        duration_hours=%s, price=%s, instructor=%s, location=%s, max_participants=%s,
                        department=%s, skill_tags=%s, difficulty_level=%s, is_mandatory=%s, is_active=%s,
                        external_url=%s
                    WHERE id=%s AND company_id=%s
                """, (
                    request.form.get('title', '').strip(),
                    request.form.get('description', '').strip(),
                    request.form.get('category', '').strip(),
                    request.form.get('tags', '').strip(),
                    request.form.get('course_type', 'internal'),
                    request.form.get('format', 'classroom'),
                    float(request.form.get('duration_hours', 0) or 0),
                    float(request.form.get('price', 0) or 0),
                    request.form.get('instructor', '').strip(),
                    request.form.get('location', '').strip(),
                    int(request.form.get('max_participants', 0) or 0) or None,
                    request.form.get('department', '').strip() or None,
                    request.form.get('skill_tags', '').strip(),
                    request.form.get('difficulty_level', 'beginner'),
                    1 if request.form.get('is_mandatory') else 0,
                    1 if request.form.get('is_active') == '1' else 0,
                    request.form.get('external_url', '').strip() or None,
                    course_id, company['id']
                ))
                current_app.mysql.connection.commit()
                cur.close()
                flash("Kursus opdateret.", "success")
                return redirect(url_for('hr_dashboard.internal_courses'))
            except Exception as e:
                current_app.logger.error(f"Error updating course: {e}")
                flash("Fejl ved opdatering.", "danger")

        departments = []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("SELECT department_name FROM company_departments WHERE company_id = %s ORDER BY department_name",
                        (company['id'],))
            departments = [r['department_name'] for r in cur.fetchall()]
            cur.close()
        except Exception:
            pass

        return render_template('fm/course_form.html',
                               company=company, course=course, departments=departments,
                               active_hr_page='courses')

    @hr_dashboard_bp.route('/courses/<int:course_id>/delete', methods=['POST'])
    def delete_internal_course(course_id):
        """Delete an internal course"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({"success": False}), 400

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            # Check enrollments
            cur.execute("""
                SELECT COUNT(*) as cnt FROM course_orders
                WHERE internal_course_id = %s AND company_id = %s AND status NOT IN ('cancelled', 'completed')
            """, (course_id, company['id']))
            active_enrollments = cur.fetchone()['cnt']
            if active_enrollments > 0:
                flash(f"Kan ikke slette — {active_enrollments} aktive tilmeldinger.", "danger")
            else:
                cur.execute("DELETE FROM company_courses WHERE id = %s AND company_id = %s",
                            (course_id, company['id']))
                current_app.mysql.connection.commit()
                flash("Kursus slettet.", "success")
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error deleting course: {e}")
            flash("Fejl ved sletning.", "danger")

        return redirect(url_for('hr_dashboard.internal_courses'))

    @hr_dashboard_bp.route('/courses/<int:course_id>/toggle', methods=['POST'])
    def toggle_internal_course(course_id):
        """Toggle course active/inactive"""
        auth_check = require_hr_access()
        if auth_check:
            return jsonify({"success": False}), 401
        company = get_company_context()
        if not company:
            return jsonify({"success": False}), 400

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                UPDATE company_courses SET is_active = NOT is_active
                WHERE id = %s AND company_id = %s
            """, (course_id, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    @hr_dashboard_bp.route('/courses/import', methods=['POST'])
    def import_courses_csv():
        """Import internal courses from CSV"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('hr_dashboard.internal_courses'))

        csv_file = request.files.get('csv_file')
        if not csv_file or not (csv_file.filename or '').lower().endswith('.csv'):
            flash("Upload venligst en CSV-fil.", "danger")
            return redirect(url_for('hr_dashboard.internal_courses'))

        def _dk_num(raw):
            # Danish exports write 1,5 / 4.500,00; both must import, not count as an error row.
            txt = str(raw or '').strip().replace(' ', '')
            if ',' in txt:
                txt = txt.replace('.', '').replace(',', '.')
            return float(txt or 0)

        try:
            stream = io.StringIO(csv_file.stream.read().decode('utf-8-sig'))
            reader = csv.DictReader(stream, delimiter=';')

            cur = current_app.mysql.connection.cursor()
            imported = 0
            errors = 0

            for row in reader:
                title = (row.get('title') or row.get('titel') or row.get('Titel') or '').strip()
                if not title:
                    errors += 1
                    continue
                try:
                    cur.execute("""
                        INSERT INTO company_courses
                            (company_id, title, description, category, tags, format,
                             duration_hours, price, instructor, location, department,
                             difficulty_level, is_mandatory, is_active, created_by)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)
                    """, (
                        company['id'],
                        title,
                        (row.get('description') or row.get('beskrivelse') or '').strip(),
                        (row.get('category') or row.get('kategori') or '').strip(),
                        (row.get('tags') or '').strip(),
                        (row.get('format') or 'classroom').strip(),
                        _dk_num(row.get('duration_hours') or row.get('varighed')),
                        _dk_num(row.get('price') or row.get('pris')),
                        (row.get('instructor') or row.get('underviser') or '').strip(),
                        (row.get('location') or row.get('lokation') or '').strip(),
                        (row.get('department') or row.get('afdeling') or '').strip() or None,
                        (row.get('difficulty_level') or row.get('niveau') or 'beginner').strip(),
                        1 if (row.get('is_mandatory') or row.get('obligatorisk') or '').strip().lower() in ('1', 'ja', 'yes', 'true') else 0,
                        session.get('user_id')
                    ))
                    imported += 1
                except Exception as e:
                    current_app.logger.warning(f"CSV import row error: {e}")
                    errors += 1

            current_app.mysql.connection.commit()
            cur.close()
            flash(f"{imported} kurser importeret. {errors} fejl." if errors else f"{imported} kurser importeret.", "success" if imported else "warning")
        except Exception as e:
            current_app.logger.error(f"CSV import error: {e}")
            flash(f"Fejl ved import: {e}", "danger")

        return redirect(url_for('hr_dashboard.internal_courses'))

    # ══════════════════════════════════════════════════════════
    # ── Supplier & Course Activation Control ──
    # ══════════════════════════════════════════════════════════

    @hr_dashboard_bp.route('/suppliers')
    def supplier_management():
        """Manage supplier/vendor preferences and course activations"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Load all unique vendors from the shared public catalog service.
            import catalog_service as catalog
            vendors = {
                vendor['name']: {'name': vendor['name'], 'course_count': vendor['course_count']}
                for vendor in catalog.get_vendors()
            }

            # Load company preferences
            cur.execute("SELECT * FROM company_supplier_preferences WHERE company_id = %s", (company['id'],))
            prefs = {r['vendor_name']: r for r in cur.fetchall()}

            # Merge: all vendors with their preference status
            vendor_list = []
            for vname, vdata in sorted(vendors.items()):
                pref = prefs.get(vname, {})
                vendor_list.append({
                    'name': vname,
                    'slug': catalog.slugify(vname),
                    'course_count': vdata['course_count'],
                    'is_active': pref.get('is_active', 1),
                    'priority': pref.get('priority', 5),
                    'notes': pref.get('notes', ''),
                    'has_preference': bool(pref)
                })

            # Count active/deactivated
            active_vendors = sum(1 for v in vendor_list if v['is_active'])
            deactivated_vendors = len(vendor_list) - active_vendors

            # Load agreements count
            try:
                cur.execute("SELECT COUNT(*) as cnt FROM company_supplier_agreements WHERE company_id = %s AND is_active = 1", (company['id'],))
                row = cur.fetchone()
                agreements_count = row['cnt'] if row else 0
            except Exception:
                agreements_count = 0

            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error loading suppliers: {e}")
            vendor_list = []
            active_vendors = 0
            deactivated_vendors = 0
            agreements_count = 0

        return render_template('fm/suppliers.html',
                               company=company,
                               vendors=vendor_list,
                               active_vendors=active_vendors,
                               deactivated_vendors=deactivated_vendors,
                               agreements_count=agreements_count,
                               active_hr_page='suppliers')

    @hr_dashboard_bp.route('/suppliers/toggle', methods=['POST'])
    def toggle_supplier():
        """Toggle a supplier active/inactive"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({"success": False}), 400

        data = request.json or request.form
        vendor_name = data.get('vendor_name', '').strip()
        is_active = int(data.get('is_active', 1))

        if not vendor_name:
            return jsonify({"success": False, "message": "Angiv et leverandørnavn"}), 400

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                INSERT INTO company_supplier_preferences (company_id, vendor_name, is_active, updated_by)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE is_active = VALUES(is_active), updated_by = VALUES(updated_by)
            """, (company['id'], vendor_name, is_active, session.get('user_id')))
            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({"success": True})
        except Exception as e:
            current_app.logger.error(f"Error toggling supplier: {e}")
            return jsonify({"success": False, "message": "Leverandøren kunne ikke opdateres. Prøv igen om lidt."}), 500

    @hr_dashboard_bp.route('/suppliers/bulk-toggle', methods=['POST'])
    def bulk_toggle_suppliers():
        """Bulk toggle suppliers"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({"success": False}), 400

        data = request.json or {}
        vendor_names = data.get('vendor_names', [])
        is_active = int(data.get('is_active', 1))

        if not vendor_names:
            return jsonify({"success": False, "message": "Vælg mindst én leverandør"}), 400

        try:
            cur = current_app.mysql.connection.cursor()
            for vn in vendor_names:
                cur.execute("""
                    INSERT INTO company_supplier_preferences (company_id, vendor_name, is_active, updated_by)
                    VALUES (%s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE is_active = VALUES(is_active), updated_by = VALUES(updated_by)
                """, (company['id'], vn, is_active, session.get('user_id')))
            current_app.mysql.connection.commit()
            cur.close()
            return jsonify({"success": True, "updated": len(vendor_names)})
        except Exception as e:
            current_app.logger.error(f"Error bulk-toggling suppliers: {e}")
            return jsonify({"success": False, "message": "Leverandørerne kunne ikke opdateres. Prøv igen om lidt."}), 500

    # ── Supplier Agreement Management ──

    @hr_dashboard_bp.route('/suppliers/agreements')
    def supplier_agreements():
        """View and manage supplier discount agreements"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT * FROM company_supplier_agreements
                WHERE company_id = %s ORDER BY vendor_name
            """, (company['id'],))
            agreements = cur.fetchall()

            # Load vendor list for the dropdown from the shared catalog service.
            import catalog_service as catalog
            vendor_names = {vendor['name'] for vendor in catalog.get_vendors()}
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error loading agreements: {e}")
            agreements = []
            vendor_names = set()

        return render_template('fm/supplier_agreements.html',
                               company=company, agreements=agreements,
                               vendor_names=sorted(vendor_names),
                               active_hr_page='suppliers')

    @hr_dashboard_bp.route('/suppliers/agreements/save', methods=['POST'])
    def save_supplier_agreement():
        """Create or update a supplier discount agreement"""
        auth_check = require_hr_manager_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('hr_dashboard.supplier_agreements'))

        vendor_name = request.form.get('vendor_name', '').strip()
        discount_type = request.form.get('discount_type', 'percentage').strip()
        discount_value = request.form.get('discount_value', '0').strip()
        agreement_name = request.form.get('agreement_name', '').strip()
        agreement_ref = request.form.get('agreement_reference', '').strip()
        valid_from = request.form.get('valid_from', '').strip() or None
        valid_until = request.form.get('valid_until', '').strip() or None
        min_participants = request.form.get('min_participants', '1').strip()
        notes = request.form.get('notes', '').strip()
        is_active = 1 if request.form.get('is_active') else 0

        if not vendor_name:
            flash("Leverandørnavn er påkrævet.", "danger")
            return redirect(url_for('hr_dashboard.supplier_agreements'))

        try:
            dval = float(discount_value)
        except ValueError:
            dval = 0

        try:
            min_p = int(min_participants)
        except ValueError:
            min_p = 1

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                INSERT INTO company_supplier_agreements
                    (company_id, vendor_name, discount_type, discount_value,
                     agreement_name, agreement_reference, valid_from, valid_until,
                     min_participants, notes, is_active, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    discount_type = VALUES(discount_type),
                    discount_value = VALUES(discount_value),
                    agreement_name = VALUES(agreement_name),
                    agreement_reference = VALUES(agreement_reference),
                    valid_from = VALUES(valid_from),
                    valid_until = VALUES(valid_until),
                    min_participants = VALUES(min_participants),
                    notes = VALUES(notes),
                    is_active = VALUES(is_active)
            """, (company['id'], vendor_name, discount_type, dval,
                  agreement_name or None, agreement_ref or None,
                  valid_from, valid_until, min_p, notes or None,
                  is_active, session.get('user_id')))
            current_app.mysql.connection.commit()
            cur.close()
            flash(f"Aftale med '{vendor_name}' gemt.", "success")
        except Exception as e:
            current_app.logger.error(f"Error saving agreement: {e}")
            flash("Fejl ved gem af aftale.", "danger")

        return redirect(url_for('hr_dashboard.supplier_agreements'))

    @hr_dashboard_bp.route('/suppliers/agreements/<int:agreement_id>/delete', methods=['POST'])
    def delete_supplier_agreement(agreement_id):
        """Delete a supplier agreement"""
        auth_check = require_hr_manager_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('hr_dashboard.supplier_agreements'))

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("DELETE FROM company_supplier_agreements WHERE id = %s AND company_id = %s",
                       (agreement_id, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Aftale slettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Error deleting agreement: {e}")
            flash("Fejl ved sletning.", "danger")

        return redirect(url_for('hr_dashboard.supplier_agreements'))

    # ══════════════════════════════════════════════════════════
    # ── Auto-Approval Policies (budget-aware auto-approval engine) ──
    # Company-scoped thresholds consumed by order_service.create_order().
    # Budget overspend ALWAYS overrides any auto-approval (safety first).
    # ══════════════════════════════════════════════════════════

    @hr_dashboard_bp.route('/approval-policies')
    @require_capability('company.policies')
    def approval_policies():
        """View and manage auto-approval policies for the company."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        policies = []
        departments = []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT * FROM company_approval_policies
                WHERE company_id = %s
                ORDER BY (department IS NULL) DESC, department
            """, (company['id'],))
            policies = cur.fetchall() or []

            # Department list for the per-department override dropdown.
            cur.execute("""
                SELECT department_name FROM company_departments
                WHERE company_id = %s ORDER BY department_name
            """, (company['id'],))
            departments = [row['department_name'] for row in cur.fetchall() if row.get('department_name')]
            cur.close()
        except Exception as e:
            current_app.logger.error(f"Error loading approval policies: {e}")
            policies, departments = [], []

        return render_template('fm/approval_policies.html',
                               company=company, policies=policies,
                               departments=departments,
                               active_hr_page='approval_policies')

    @hr_dashboard_bp.route('/approval-policies/save', methods=['POST'])
    @require_capability('company.policies')
    def save_approval_policy():
        """Create or update an auto-approval policy (company-wide or per-dept)."""
        auth_check = require_hr_manager_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('hr_dashboard.approval_policies'))

        policy_id = request.form.get('policy_id', '').strip()
        department = request.form.get('department', '').strip() or None
        auto_under_raw = request.form.get('auto_approve_under', '0').strip()
        require_over_raw = request.form.get('require_approval_over', '').strip()
        is_active = 1 if request.form.get('is_active') else 0

        try:
            auto_under = float(auto_under_raw or 0)
        except ValueError:
            auto_under = 0.0
        if auto_under < 0:
            auto_under = 0.0

        require_over = None
        if require_over_raw:
            try:
                require_over = float(require_over_raw)
                if require_over < 0:
                    require_over = None
            except ValueError:
                require_over = None

        try:
            cur = current_app.mysql.connection.cursor()
            if policy_id:
                # Update — strictly company-scoped (anti-IDOR via company_id).
                cur.execute("""
                    UPDATE company_approval_policies
                    SET department = %s, auto_approve_under = %s,
                        require_approval_over = %s, is_active = %s
                    WHERE id = %s AND company_id = %s
                """, (department, auto_under, require_over, is_active,
                      policy_id, company['id']))
            else:
                cur.execute("""
                    INSERT INTO company_approval_policies
                        (company_id, department, auto_approve_under,
                         require_approval_over, is_active, created_by)
                    VALUES (%s, %s, %s, %s, %s, %s)
                """, (company['id'], department, auto_under, require_over,
                      is_active, session.get('user_id')))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Godkendelsespolitik gemt.", "success")
        except Exception as e:
            current_app.logger.error(f"Error saving approval policy: {e}")
            flash("Fejl ved gem af politik.", "danger")

        return redirect(url_for('hr_dashboard.approval_policies'))

    @hr_dashboard_bp.route('/approval-policies/<int:policy_id>/delete', methods=['POST'])
    @require_capability('company.policies')
    def delete_approval_policy(policy_id):
        """Delete an auto-approval policy (company-scoped)."""
        auth_check = require_hr_manager_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('hr_dashboard.approval_policies'))

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute(
                "DELETE FROM company_approval_policies WHERE id = %s AND company_id = %s",
                (policy_id, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Politik slettet.", "success")
        except Exception as e:
            current_app.logger.error(f"Error deleting approval policy: {e}")
            flash("Fejl ved sletning.", "danger")

        return redirect(url_for('hr_dashboard.approval_policies'))

    # ══════════════════════════════════════════════════════════
    # ── Industry Benchmarking (k-anonymous cohort comparison) ──
    # ══════════════════════════════════════════════════════════

    @hr_dashboard_bp.route('/benchmarking')
    @require_capability('company.analytics')
    def benchmarking_view():
        """Anonymous industry benchmark for the company (k-anonymity enforced
        inside benchmarking.benchmark)."""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        try:
            import benchmarking
            data = benchmarking.benchmark(company['id'])
        except Exception as e:
            current_app.logger.error(f"Error loading benchmarking: {e}")
            data = None

        return render_template('fm/benchmarking.html',
                               company=company, data=data,
                               active_hr_page='benchmarking')

    # ══════════════════════════════════════════════════════════
    # ── Chatbot Configuration ──
    # ══════════════════════════════════════════════════════════

    @hr_dashboard_bp.route('/chatbot-settings', methods=['GET', 'POST'])
    def chatbot_settings():
        """Configure chatbot behavior for company employees (GET: settings hub, N-4.6)"""
        auth_check = require_hr_manager_access()
        if auth_check:
            return auth_check
        from settings_hub import hub_redirect
        _hub = hub_redirect('chatbot')
        if _hub is not None:
            return _hub
        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        if request.method == 'POST':
            try:
                cur = current_app.mysql.connection.cursor()
                course_mode = request.form.get('chatbot_course_mode', 'both')
                internal_weight = int(request.form.get('chatbot_internal_weight', 50))
                custom_instructions = request.form.get('chatbot_custom_instructions', '').strip()
                show_external = 1 if request.form.get('chatbot_show_external') else 0
                show_internal = 1 if request.form.get('chatbot_show_internal') else 0

                # Validate
                if course_mode not in ('internal_only', 'external_only', 'both'):
                    course_mode = 'both'
                internal_weight = max(0, min(100, internal_weight))

                cur.execute("""
                    INSERT INTO company_settings (company_id, chatbot_course_mode, chatbot_internal_weight,
                        chatbot_custom_instructions, chatbot_show_external, chatbot_show_internal)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        chatbot_course_mode = VALUES(chatbot_course_mode),
                        chatbot_internal_weight = VALUES(chatbot_internal_weight),
                        chatbot_custom_instructions = VALUES(chatbot_custom_instructions),
                        chatbot_show_external = VALUES(chatbot_show_external),
                        chatbot_show_internal = VALUES(chatbot_show_internal)
                """, (company['id'], course_mode, internal_weight, custom_instructions,
                      show_external, show_internal))
                current_app.mysql.connection.commit()
                cur.close()
                flash("Chatbot-indstillinger gemt.", "success")
            except Exception as e:
                current_app.logger.error(f"Error saving chatbot settings: {e}")
                flash("Fejl ved gemning af indstillinger.", "danger")
            return redirect(url_for('hr_dashboard.chatbot_settings'))

        # GET: load current settings
        settings = {}
        internal_course_count = 0
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("SELECT * FROM company_settings WHERE company_id = %s", (company['id'],))
            settings = cur.fetchone() or {}
            cur.execute("SELECT COUNT(*) as cnt FROM company_courses WHERE company_id = %s AND is_active = 1",
                        (company['id'],))
            internal_course_count = cur.fetchone()['cnt']
            cur.close()
        except Exception:
            pass

        return render_template('fm/chatbot_settings.html',
                               company=company,
                               settings=settings,
                               internal_course_count=internal_course_count,
                               active_hr_page='chatbot_settings')

    @hr_dashboard_bp.route('/widget')
    def widget_creator():
        """Widget embed code generator with live preview (opened through the settings hub)"""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        from settings_hub import hub_redirect
        _hub = hub_redirect('chatbot', view='widget')
        if _hub is not None:
            return _hub

        company = get_company_context()
        if not company:
            flash("Virksomhed ikke fundet.", "danger")
            return redirect(url_for('hr_dashboard.dashboard'))

        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        cur.execute("SELECT * FROM company_widget_settings WHERE company_id = %s", (company['id'],))
        widget = cur.fetchone()
        cur.close()

        return render_template('fm/widget_creator.html',
                              company=company, widget=widget,
                              active_hr_page='widget')

    @hr_dashboard_bp.route('/widget/save', methods=['POST'])
    def widget_save():
        """Save widget customization settings"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            return jsonify({"success": False, "message": "Virksomhed ikke fundet"}), 400

        import secrets

        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        cur.execute("SELECT id, widget_token FROM company_widget_settings WHERE company_id = %s", (company['id'],))
        existing = cur.fetchone()

        theme_primary = request.form.get('theme_primary_color', '#4F46E5').strip()
        theme_text = request.form.get('theme_text_color', '#FFFFFF').strip()
        theme_bg = request.form.get('theme_bg_color', '#FFFFFF').strip()
        position = request.form.get('position', 'bottom-right').strip()
        widget_title = request.form.get('widget_title', 'Kursusrådgiver').strip()
        welcome_msg = request.form.get('welcome_message', '').strip()
        widget_size = request.form.get('widget_size', 'medium').strip()
        show_branding = 1 if request.form.get('show_branding') else 0
        is_active = 1 if request.form.get('is_active') else 0
        custom_css = request.form.get('custom_css', '').strip()
        allowed_domains = request.form.get('allowed_domains', '').strip()

        try:
            if existing:
                cur.execute("""
                    UPDATE company_widget_settings SET
                        is_active=%s, theme_primary_color=%s, theme_text_color=%s, theme_bg_color=%s,
                        position=%s, widget_title=%s, welcome_message=%s, widget_size=%s,
                        show_branding=%s, custom_css=%s, allowed_domains=%s
                    WHERE company_id=%s
                """, (is_active, theme_primary, theme_text, theme_bg,
                      position, widget_title, welcome_msg, widget_size,
                      show_branding, custom_css or None, allowed_domains or None, company['id']))
                widget_token = existing['widget_token']
            else:
                widget_token = 'wt_' + secrets.token_hex(30)
                cur.execute("""
                    INSERT INTO company_widget_settings
                        (company_id, widget_token, is_active, theme_primary_color, theme_text_color,
                         theme_bg_color, position, widget_title, welcome_message, widget_size,
                         show_branding, custom_css, allowed_domains)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (company['id'], widget_token, is_active, theme_primary, theme_text, theme_bg,
                      position, widget_title, welcome_msg, widget_size,
                      show_branding, custom_css or None, allowed_domains or None))

            current_app.mysql.connection.commit()
            cur.close()
            flash("Widget-indstillinger gemt.", "success")
        except Exception as e:
            current_app.logger.error(f"Error saving widget settings: {e}")
            flash("Fejl ved gem af widget-indstillinger.", "danger")

        return redirect(url_for('hr_dashboard.widget_creator'))

    @hr_dashboard_bp.route('/widget/regenerate-token', methods=['POST'])
    def widget_regenerate_token():
        """Regenerate the widget authentication token"""
        auth_check = require_hr_manager_access(as_json=True)
        if auth_check:
            return auth_check

        company = get_company_context()
        if not company:
            return jsonify({"success": False}), 400

        import secrets
        new_token = 'wt_' + secrets.token_hex(30)

        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("UPDATE company_widget_settings SET widget_token = %s WHERE company_id = %s",
                       (new_token, company['id']))
            current_app.mysql.connection.commit()
            cur.close()
            flash("Widget-token er fornyet. Opdater embed-koden på din hjemmeside.", "warning")
        except Exception as e:
            current_app.logger.error(f"Error regenerating widget token: {e}")
            flash("Fejl ved fornyelse af token.", "danger")

        return redirect(url_for('hr_dashboard.widget_creator'))

    # ══════════════════════════════════════════════════════════════════
    # Feature 1: Manager Team Cockpit (activates company_users.manager_user_id)
    # ══════════════════════════════════════════════════════════════════
    @hr_dashboard_bp.route('/team')
    def team_cockpit():
        """Manager view: the logged-in user's direct reports + orders awaiting
        MY approval. A direct report is a company_users row whose
        manager_user_id == my users.id (session user_id)."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedsoplysninger ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        manager_id = session.get('user_id')
        # ONE "Mit team" page (N-3.5): direct reports OR the whole department.
        # HR roles may look at any department via ?department=; everyone else
        # only at their own.
        scope = 'department' if request.args.get('scope') == 'department' else 'reports'
        my_dept = (company.get('department') or '').strip()
        dept = my_dept
        req_dept = (request.args.get('department') or '').strip()
        if req_dept and can('company.analytics'):
            dept, scope = req_dept, 'department'
        if scope == 'department' and not dept:
            scope = 'reports'
            flash("Du er ikke tilknyttet en afdeling, så her vises dine direkte referencer.", "info")
        dept_budget, dept_orders = None, []
        reports = []
        pending_for_me = []
        summary = {'team_size': 0, 'avg_progress': 0, 'pending_approvals': 0,
                   'total_completed': 0, 'with_gaps': 0}
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Direct reports + learning snapshot (company-scoped, manager-scoped).
            cur.execute("""
                SELECT
                    cu.user_id,
                    COALESCE(cu.full_name, u.username) AS name,
                    u.username,
                    cu.department, cu.job_title, cu.status,
                    COUNT(DISTINCT co.id) AS courses_enrolled,
                    COUNT(DISTINCT CASE WHEN (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed') THEN co.id END) AS courses_completed,
                    COUNT(DISTINCT CASE WHEN co.status = 'pending_approval' THEN co.id END) AS orders_pending_approval,
                    COALESCE(AVG(elp.progress_percentage), 0) AS avg_progress
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                LEFT JOIN course_orders co
                    ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                LEFT JOIN employee_learning_progress elp
                    ON cu.user_id = elp.user_id AND cu.company_id = elp.company_id
                WHERE cu.company_id = %s AND """ + ("cu.department = %s" if scope == 'department' else "cu.manager_user_id = %s") + """
                GROUP BY cu.user_id, name, u.username, cu.department, cu.job_title, cu.status
                ORDER BY name
            """, (company['id'], dept if scope == 'department' else manager_id))
            reports = cur.fetchall() or []

            report_ids = [r['user_id'] for r in reports if r.get('user_id')]

            # Skill-gap snapshot per report: count skills below target level.
            gaps_by_user = {}
            if report_ids:
                placeholders = ','.join(['%s'] * len(report_ids))
                cur.execute(f"""
                    SELECT esm.employee_id AS user_id,
                           COUNT(*) AS gap_count
                    FROM employee_skills_matrix esm
                    WHERE esm.company_id = %s
                      AND esm.employee_id IN ({placeholders})
                      AND esm.target_level > 0
                      AND COALESCE(esm.current_level, 0) < esm.target_level
                    GROUP BY esm.employee_id
                """, tuple([company['id']] + report_ids))
                for row in cur.fetchall() or []:
                    gaps_by_user[row['user_id']] = int(row['gap_count'] or 0)

            for r in reports:
                r['skill_gaps'] = gaps_by_user.get(r['user_id'], 0)

            # Orders awaiting MY approval: pending order_approvals where the
            # requester's manager_user_id == me (manager-of-record approvals).
            cur.execute("""
                SELECT oa.id AS approval_id, oa.order_id, oa.status, oa.requested_at,
                       co.product_title, co.price, co.department,
                       COALESCE(reqcu.full_name, requ.username) AS requester_name,
                       reqcu.department AS requester_department
                FROM order_approvals oa
                JOIN course_orders co ON oa.order_id = co.order_id
                JOIN company_users reqcu
                    ON oa.requester_user_id = reqcu.user_id AND oa.company_id = reqcu.company_id
                JOIN users requ ON oa.requester_user_id = requ.id
                WHERE oa.company_id = %s
                  AND oa.status = 'pending'
                  AND """ + ("co.department = %s" if scope == 'department' else "reqcu.manager_user_id = %s") + """
                ORDER BY oa.requested_at DESC
                LIMIT 50
            """, (company['id'], dept if scope == 'department' else manager_id))
            pending_for_me = cur.fetchall() or []

            if scope == 'department':
                cur.execute("""
                    SELECT annual_budget, spent FROM department_budgets
                    WHERE company_id = %s AND department = %s AND fiscal_year = %s
                """, (company['id'], dept, date.today().year))
                b = cur.fetchone()
                annual = float(b['annual_budget'] or 0) if b else 0
                spent = float(b['spent'] or 0) if b else 0
                dept_budget = {'annual': annual, 'spent': spent, 'remaining': annual - spent,
                               'utilization': round(spent / annual * 100, 1) if annual > 0 else 0,
                               'has_budget': bool(b)}
                cur.execute("""
                    SELECT co.order_id, co.product_title, co.price, co.status, co.created_at,
                           COALESCE(cu.full_name, co.username) AS name
                    FROM course_orders co
                    LEFT JOIN company_users cu ON cu.user_id = co.user_id AND cu.company_id = co.company_id
                    WHERE co.company_id = %s AND co.department = %s
                    ORDER BY co.created_at DESC LIMIT 15
                """, (company['id'], dept))
                dept_orders = cur.fetchall() or []
            cur.close()

            # Summary KPIs.
            summary['team_size'] = len(reports)
            summary['pending_approvals'] = len(pending_for_me)
            summary['total_completed'] = sum(int(r.get('courses_completed') or 0) for r in reports)
            summary['with_gaps'] = sum(1 for r in reports if (r.get('skill_gaps') or 0) > 0)
            if reports:
                summary['avg_progress'] = round(
                    sum(float(r.get('avg_progress') or 0) for r in reports) / len(reports), 1)
        except Exception as e:
            current_app.logger.error(f"Error loading team cockpit: {e}")
            flash("Teamoverblikket kunne ikke indlæses. Prøv igen om lidt.", "danger")
            reports, pending_for_me = [], []

        return render_template('fm/team_cockpit.html',
                               company=company,
                               reports=reports,
                               pending_for_me=pending_for_me,
                               summary=summary,
                               scope=scope, department=dept, my_department=my_dept,
                               dept_budget=dept_budget, dept_orders=dept_orders,
                               active_hr_page='team')

    # ══════════════════════════════════════════════════════════════════
    # Feature 2: Compliance Requirement Matrix (read-only derived status)
    # ══════════════════════════════════════════════════════════════════
    @hr_dashboard_bp.route('/compliance')
    def compliance_matrix():
        """Read compliance_requirements (company-scoped) and DERIVE per-employee
        status (compliant / expiring / overdue) from completed courses within the
        recurrence window. Nothing is stored; status is computed at read time."""
        auth_check = require_hr_manager_access(cap='hr.analytics')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedsoplysninger ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        matrix = []
        departments = []
        roles = []
        totals = {'requirements': 0, 'compliant': 0, 'expiring': 0, 'overdue': 0}
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)

            # Requirements for this company.
            cur.execute("""
                SELECT id, title, category, applies_to_department, applies_to_role,
                       required_course_handle, recurrence_months, is_statutory, created_at
                FROM compliance_requirements
                WHERE company_id = %s
                ORDER BY is_statutory DESC, category, title
            """, (company['id'],))
            requirements = cur.fetchall() or []

            # All active employees with the fields needed to scope a requirement.
            cur.execute("""
                SELECT cu.user_id,
                       COALESCE(cu.full_name, u.username) AS name,
                       u.username, cu.department, cu.role, cu.job_title
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                WHERE cu.company_id = %s AND cu.status = 'active'
                ORDER BY name
            """, (company['id'],))
            employees = cur.fetchall() or []

            # Build a per-user completion index from course_orders (the schema's
            # primary derivation source). Each entry: (handle, title, category, completed_at).
            # course_orders has no category column, so category is matched via title/handle.
            cur.execute("""
                SELECT co.user_id,
                       LOWER(COALESCE(co.product_handle, '')) AS handle,
                       LOWER(COALESCE(co.product_title, '')) AS title,
                       COALESCE(co.completion_date, co.updated_at, co.created_at) AS completed_at
                FROM course_orders co
                WHERE co.company_id = %s AND (co.status = 'completed' OR COALESCE(co.completion_status, '') = 'completed')
            """, (company['id'],))
            completions = cur.fetchall() or []

            # Optional secondary source: user_completed_courses (per the contract),
            # tolerated if the table exists; ignored otherwise.
            try:
                cur.execute("""
                    SELECT cu.user_id,
                           LOWER(COALESCE(ucc.course_handle, '')) AS handle,
                           LOWER(COALESCE(ucc.course_title, '')) AS title,
                           ucc.completed_date AS completed_at
                    FROM user_completed_courses ucc
                    JOIN users uu ON uu.username = ucc.username
                    JOIN company_users cu ON cu.user_id = uu.id AND cu.company_id = %s
                    WHERE cu.status = 'active'
                """, (company['id'],))
                for c in (cur.fetchall() or []):
                    c['completed_at'] = _parse_when(c.get('completed_at'))
                    completions.append(c)
            except Exception:
                # Table may not exist on this tenant; course_orders is sufficient.
                pass
            # Certifications count too (N-4.3): a valid certificate satisfies a
            # requirement whose title/category/handle it matches. An explicit
            # expiry date wins over the recurrence window.
            try:
                cur.execute("""
                    SELECT cu.user_id, LOWER(COALESCE(uc.name, '')) AS title, '' AS handle,
                           uc.issue_date AS completed_at, uc.expiry_date AS expiry
                    FROM user_certifications uc
                    JOIN users uu ON uu.username = uc.username
                    JOIN company_users cu ON cu.user_id = uu.id AND cu.company_id = %s
                    WHERE cu.status = 'active'
                """, (company['id'],))
                for c in (cur.fetchall() or []):
                    c['completed_at'] = _parse_when(c.get('completed_at')) or datetime.now()
                    c['expiry'] = _parse_when(c.get('expiry'))
                    completions.append(c)
            except Exception:
                pass
            cur.close()

            # Index completions by user_id.
            comp_by_user = defaultdict(list)
            for c in completions:
                comp_by_user[c['user_id']].append(c)

            now = datetime.now()

            def _matches(req, emp):
                dept = req.get('applies_to_department')
                role = req.get('applies_to_role')
                if dept and (emp.get('department') or '') != dept:
                    return False
                if role and (emp.get('role') or '') != role:
                    return False
                return True

            def _status_for(req, emp):
                """Return 'compliant' | 'expiring' | 'overdue' for one (req, emp)."""
                handle = (req.get('required_course_handle') or '').strip().lower()
                category = (req.get('category') or '').strip().lower()
                recurrence = int(req.get('recurrence_months') or 0)

                # Find the most recent matching completion.
                best = None
                explicit_expiry = None
                for c in comp_by_user.get(emp['user_id'], []):
                    matched = False
                    if handle and (handle == c['handle'] or handle in c['title']):
                        matched = True
                    elif not handle and category and (
                            category in c['title'] or category in c['handle']):
                        matched = True
                    if not matched:
                        continue
                    when = c.get('completed_at')
                    if when is None:
                        continue
                    if not isinstance(when, datetime):
                        try:
                            when = datetime.combine(when, datetime.min.time())
                        except Exception:
                            continue
                    if best is None or when > best:
                        best = when
                        explicit_expiry = c.get('expiry')

                if best is None:
                    return 'overdue'  # missing == overdue per the contract
                if explicit_expiry is not None:
                    if explicit_expiry < now:
                        return 'overdue'
                    return 'expiring' if (explicit_expiry - now).days < 60 else 'compliant'
                if recurrence <= 0:
                    return 'compliant'  # one-time, never expires
                expiry = best + timedelta(days=recurrence * 30)
                if expiry < now:
                    return 'overdue'
                if (expiry - now).days < 60:
                    return 'expiring'
                return 'compliant'

            for req in requirements:
                applicable = [e for e in employees if _matches(req, e)]
                row = {
                    'requirement': req,
                    'applicable': len(applicable),
                    'compliant': 0, 'expiring': 0, 'overdue': 0,
                    'employees': [],
                }
                for emp in applicable:
                    st = _status_for(req, emp)
                    row[st] += 1
                    row['employees'].append({
                        'user_id': emp['user_id'],
                        'name': emp['name'],
                        'department': emp.get('department'),
                        'status': st,
                    })
                # Compliance rate for the requirement.
                row['rate'] = round((row['compliant'] / row['applicable'] * 100), 0) if row['applicable'] else 0
                matrix.append(row)
                totals['compliant'] += row['compliant']
                totals['expiring'] += row['expiring']
                totals['overdue'] += row['overdue']

            totals['requirements'] = len(requirements)
            departments = sorted({(e.get('department') or '') for e in employees if e.get('department')})
            roles = sorted({(e.get('role') or '') for e in employees if e.get('role')})
        except Exception as e:
            current_app.logger.error(f"Error loading compliance matrix: {e}")
            flash("Compliance-matricen kunne ikke indlæses. Prøv igen om lidt.", "danger")
            matrix, totals = [], {'requirements': 0, 'compliant': 0, 'expiring': 0, 'overdue': 0}

        # ── "Most-at-risk requirements" bar data (k-anon-safe) ───────────────
        # The donut shows company-wide totals (already aggregated → safe). This
        # bar is a PER-REQUIREMENT breakdown, so a requirement that applies to a
        # tiny group (e.g. one person in a department) could re-identify that
        # individual from an "X mangler" bar. The cohort whose smallness matters
        # is row['applicable'] (how many employees the requirement covers), so we
        # suppress any requirement applicable to fewer than k employees BEFORE it
        # reaches the chart. The route's own totals/matrix table are unchanged;
        # only this aggregate visual is k-floored.
        at_risk_chart = []
        compliance_anon = None
        try:
            # Candidate rows: requirements that actually have at-risk employees
            # (expiring or overdue), carrying the applicable-cohort size used by
            # the k-anon floor and an explicit at-risk total used for sorting.
            candidates = []
            for row in matrix:
                ex = int(row.get('expiring') or 0)
                ov = int(row.get('overdue') or 0)
                if (ex + ov) <= 0:
                    continue
                req = row.get('requirement') or {}
                candidates.append({
                    'title': (req.get('title') or 'Uden titel'),
                    'is_statutory': bool(req.get('is_statutory')),
                    'expiring': ex,
                    'overdue': ov,
                    'at_risk': ex + ov,
                    '_cohort': int(row.get('applicable') or 0),
                })

            if _kanon is not None:
                # Drop (not merge) sub-k requirements: a merged "Anonymiseret"
                # bar across heterogeneous requirements has no meaning, and the
                # donut already carries the true company-wide at-risk totals.
                kept, note = _kanon.suppress_small_groups(candidates, '_cohort')
                kept = [r for r in kept if isinstance(r, dict) and '_cohort' in r]
                if note and note.get('suppressed'):
                    compliance_anon = note.get('note_da')
            else:
                # Fail closed: without the k-anon helper we cannot prove any
                # per-requirement cohort is >= k, so we surface nothing rather
                # than risk exposing a single-person requirement.
                kept = []
                if candidates:
                    compliance_anon = ('Krav for små grupper er skjult af hensyn '
                                       'til anonymitet')

            # Sort most-at-risk first; cap to keep the chart legible.
            kept.sort(key=lambda r: (r.get('at_risk', 0), r.get('overdue', 0)), reverse=True)
            at_risk_chart = kept[:8]
        except Exception as e:
            current_app.logger.error(f"Error building compliance at-risk chart: {e}")
            at_risk_chart = []

        if request.args.get('format') == 'csv':
            import report_exports
            labels = {'compliant': 'Opfyldt', 'expiring': 'Udløber snart', 'overdue': 'Mangler / udløbet'}
            csv_rows = []
            for row in matrix:
                for emp in row['employees']:
                    csv_rows.append([row['requirement'].get('title'), row['requirement'].get('category') or '',
                                     'Ja' if row['requirement'].get('is_statutory') else 'Nej',
                                     emp['name'], emp.get('department') or '', labels.get(emp['status'], emp['status'])])
            if not csv_rows:
                flash("Der er ingen compliance-data at eksportere endnu.", "warning")
                return redirect(url_for('hr_dashboard.compliance_matrix'))
            return current_app.response_class(
                report_exports.to_csv(['Krav', 'Kategori', 'Lovpligtigt', 'Medarbejder', 'Afdeling', 'Status'], csv_rows),
                mimetype='text/csv; charset=utf-8',
                headers={'Content-Disposition': 'attachment; filename=compliance_%s.csv' % datetime.now().strftime('%Y%m%d')})

        return render_template('fm/compliance.html',
                               company=company,
                               matrix=matrix,
                               totals=totals,
                               departments=departments,
                               roles=roles,
                               at_risk_chart=at_risk_chart,
                               compliance_anon=compliance_anon,
                               active_hr_page='compliance')

    @hr_dashboard_bp.route('/compliance/add', methods=['POST'])
    def add_compliance_requirement():
        """Seed a compliance requirement so HR can build the matrix."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedsoplysninger ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        title = (request.form.get('title') or '').strip()
        category = (request.form.get('category') or '').strip()
        dept = (request.form.get('applies_to_department') or '').strip() or None
        role = (request.form.get('applies_to_role') or '').strip() or None
        handle = (request.form.get('required_course_handle') or '').strip() or None
        try:
            recurrence = int(request.form.get('recurrence_months') or 0)
        except (ValueError, TypeError):
            recurrence = 0
        if recurrence < 0:
            recurrence = 0
        is_statutory = 1 if request.form.get('is_statutory') in ('1', 'on', 'true', 'ja') else 0

        if not title:
            flash("Titel på kravet er påkrævet.", "warning")
            return redirect(url_for('hr_dashboard.compliance_matrix'))

        try:
            cur = current_app.mysql.connection.cursor()
            cur.execute("""
                INSERT INTO compliance_requirements
                    (company_id, title, category, applies_to_department, applies_to_role,
                     required_course_handle, recurrence_months, is_statutory)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (company['id'], title[:255], category[:100] if category else None,
                  dept, role, handle, recurrence, is_statutory))
            current_app.mysql.connection.commit()
            cur.close()
            flash(f"Compliance-kravet '{title}' er tilføjet.", "success")
        except Exception as e:
            current_app.logger.error(f"Error adding compliance requirement: {e}")
            flash("Fejl ved oprettelse af compliance-krav.", "danger")
        return redirect(url_for('hr_dashboard.compliance_matrix'))

    def _req_form_values():
        title = (request.form.get('title') or '').strip()
        try:
            recurrence = max(0, int(request.form.get('recurrence_months') or 0))
        except (ValueError, TypeError):
            recurrence = 0
        return dict(
            title=title[:255], category=(request.form.get('category') or '').strip()[:100] or None,
            dept=(request.form.get('applies_to_department') or '').strip() or None,
            role=(request.form.get('applies_to_role') or '').strip() or None,
            handle=(request.form.get('required_course_handle') or '').strip() or None,
            recurrence=recurrence,
            statutory=1 if request.form.get('is_statutory') in ('1', 'on', 'true', 'ja') else 0)

    @hr_dashboard_bp.route('/compliance/<int:req_id>/edit', methods=['POST'])
    def edit_compliance_requirement(req_id):
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        v = _req_form_values()
        if not v['title']:
            flash("Titel på kravet er påkrævet.", "warning")
            return redirect(url_for('hr_dashboard.compliance_matrix'))
        conn = current_app.mysql.connection
        cur = conn.cursor()
        cur.execute("""
            UPDATE compliance_requirements
            SET title = %s, category = %s, applies_to_department = %s, applies_to_role = %s,
                required_course_handle = %s, recurrence_months = %s, is_statutory = %s
            WHERE id = %s AND company_id = %s
        """, (v['title'], v['category'], v['dept'], v['role'], v['handle'], v['recurrence'],
              v['statutory'], req_id, company['id']))
        changed = cur.rowcount
        conn.commit()
        cur.close()
        flash("Kravet er opdateret." if changed else "Kravet blev ikke fundet.", "success" if changed else "warning")
        return redirect(url_for('hr_dashboard.compliance_matrix'))

    @hr_dashboard_bp.route('/compliance/<int:req_id>/delete', methods=['POST'])
    def delete_compliance_requirement(req_id):
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        conn = current_app.mysql.connection
        cur = conn.cursor()
        cur.execute("DELETE FROM compliance_requirements WHERE id = %s AND company_id = %s", (req_id, company['id']))
        changed = cur.rowcount
        conn.commit()
        cur.close()
        flash("Kravet er slettet." if changed else "Kravet blev ikke fundet.", "success" if changed else "warning")
        return redirect(url_for('hr_dashboard.compliance_matrix'))

    @hr_dashboard_bp.route('/compliance/<int:req_id>/assign', methods=['POST'])
    def assign_compliance_course(req_id):
        """"Tildel påkrævet kursus": order the requirement's course for every
        applicable employee who has no open or completed order for it. The orders
        go through order_service (pending_approval, budget rules, notifications)."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return redirect(url_for('auth.login'))
        import compliance_assign
        conn = current_app.mysql.connection
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        import order_service
        ctx = order_service.OrderContext.from_session(source='compliance')
        ctx.company_id = company['id']
        result = compliance_assign.assign_required_course(cur, ctx, company['id'], req_id)
        conn.commit()
        cur.close()
        flash(result['message'], 'success' if result.get('created') else 'warning')
        return redirect(url_for('hr_dashboard.compliance_matrix'))

    # ══════════════════════════════════════════════════════════════════
    # Feature 3: HR Bulk-Assign Learning Path + Nudge
    # ══════════════════════════════════════════════════════════════════
    @hr_dashboard_bp.route('/assign-path', methods=['GET'])
    def bulk_assign_form():
        """Form: pick a learning path + multiple employees to assign + nudge."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedsoplysninger ikke fundet.", "danger")
            return redirect(url_for('auth.login'))

        paths = []
        employees = []
        departments = []
        try:
            cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
            cur.execute("""
                SELECT id, path_name, path_category, difficulty_level
                FROM learning_paths
                WHERE company_id = %s AND is_active = 1
                ORDER BY path_name
            """, (company['id'],))
            paths = cur.fetchall() or []

            cur.execute("""
                SELECT cu.user_id,
                       COALESCE(cu.full_name, u.username) AS name,
                       u.username, cu.department, cu.job_title
                FROM company_users cu
                JOIN users u ON cu.user_id = u.id
                WHERE cu.company_id = %s AND cu.status = 'active'
                ORDER BY cu.department, name
            """, (company['id'],))
            employees = cur.fetchall() or []
            cur.close()
            departments = sorted({(e.get('department') or '') for e in employees if e.get('department')})
        except Exception as e:
            current_app.logger.error(f"Error loading bulk-assign form: {e}")
            flash("Fejl ved indlæsning af tildelingsformular.", "danger")

        return render_template('fm/bulk_assign.html',
                               company=company,
                               preselect_department=(request.args.get('department') or '').strip(),
                               focus_skill=(request.args.get('skill') or '').strip(),
                               paths=paths,
                               employees=employees,
                               departments=departments,
                               active_hr_page='assign_path')

    @hr_dashboard_bp.route('/assign-path', methods=['POST'])
    def bulk_assign_path():
        """Assign one learning path to many hand-picked employees. Like every path assignment this
        is a review first: the page shows each order, the cost and the departments' budgets, and
        "Bekræft og tildel" posts to ``assign_learning_path``. Nothing is created here."""
        auth_check = require_hr_access()
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            flash("Virksomhedsoplysninger ikke fundet.", "danger")
            return redirect(url_for('auth.login'))
        if not can('company.workspace'):
            flash("Du har ikke rettigheder til at tildele læringsforløb.", "danger")
            return redirect(url_for('hr_dashboard.bulk_assign_form'))
        try:
            path_id = int(request.form.get('path_id') or 0)
        except (ValueError, TypeError):
            path_id = 0
        if not path_id:
            flash("Vælg et læringsforløb.", "warning")
            return redirect(url_for('hr_dashboard.bulk_assign_form'))
        values = request.form.copy()
        values['assign_type'] = 'selected'
        if not (values.getlist('employee_ids[]') or values.getlist('employee_ids')):
            flash("Vælg mindst en medarbejder.", "warning")
            return redirect(url_for('hr_dashboard.bulk_assign_form'))
        return _render_path_review(path_id, values)

    # ── S-4.4: per-goal sharing ("Del med medarbejder") ──────────────────────
    # JSON endpoints; the two-section HR view ("Delt med medarbejderen" /
    # "Kun synligt for HR") is the UX side of N-3.5 and builds on these.

    def _employee_in_scope(company, user_id):
        """The employee row if they belong to this company (and, for a
        department head, to their own department); else None."""
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        try:
            cur.execute("SELECT user_id, department FROM company_users WHERE company_id = %s AND user_id = %s LIMIT 1",
                        (company['id'], user_id))
            row = cur.fetchone()
        finally:
            cur.close()
        if not row:
            return None
        scope = _dept_scope(company)
        if scope is not None and (row.get('department') or '') != scope:
            return None
        return row

    @hr_dashboard_bp.route('/employee/<int:user_id>/goals', methods=['POST'])
    def employee_goals_create(user_id):
        auth_check = require_hr_manager_access(as_json=True, cap='hr.employees.manage')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company or not _employee_in_scope(company, user_id):
            return jsonify({'success': False, 'message': 'Medarbejder ikke fundet.'}), 404
        data = request.get_json(silent=True) or request.form
        title = (data.get('title') or '').strip()
        if not title:
            return jsonify({'success': False, 'message': 'Angiv en titel til målet.'}), 400
        import goal_sharing
        shared = str(data.get('shared', '')).lower() in ('1', 'true', 'on', 'ja')
        goal_id = goal_sharing.create_goal(
            current_app.mysql.connection, company_id=company['id'], employee_user_id=user_id, title=title,
            description=data.get('description') or '', target_date=data.get('target_date') or None,
            shared=shared, actor_user_id=session.get('user_id'), note=data.get('note'))
        if shared:
            from security_audit import audit
            audit('hr.goal.share', 'employee_goal', goal_id, 'Mål oprettet og delt med medarbejder %s' % user_id,
                  company_id=company['id'])
        return jsonify({'success': True, 'goal_id': goal_id, 'shared': shared}), 201

    @hr_dashboard_bp.route('/settings/ai-hr-goals', methods=['POST'])
    def set_ai_hr_goals():
        auth_check = require_hr_manager_access(as_json=True, cap='company.settings')
        if auth_check:
            return auth_check
        company = get_company_context()
        if not company:
            return jsonify({'success': False, 'message': 'Virksomhed ikke fundet.'}), 404
        data = request.get_json(silent=True) or request.form
        enabled = str(data.get('enabled', '1')).lower() in ('1', 'true', 'on', 'ja')
        import goal_sharing
        goal_sharing.set_company_ai_sharing(current_app.mysql.connection, company['id'], enabled)
        from security_audit import audit
        audit('company.ai_hr_goals', 'company_settings', company['id'],
              'AI-adgang til delte HR-mål %s' % ('slået til' if enabled else 'slået fra'), company_id=company['id'])
        try:
            import learner_context
            learner_context.clear_cache()
        except Exception:
            pass
        return jsonify({'success': True, 'enabled': enabled})

    return hr_dashboard_bp

# Create the blueprint instance
hr_dashboard_bp = create_hr_dashboard_blueprint()
