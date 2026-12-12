from flask import Blueprint, jsonify, session, current_app, request, Response, stream_with_context
from auth_decorators import login_required
import io as _cv_io
import json
import hashlib as _cv_hashlib
import threading as _cv_thread
import time as _cv_time

# CV upload hardening: bound the upload + whitelist the types the extractor
# actually handles, so a 10 GB or wrong-type file can't hang a worker.
_MAX_CV_BYTES = 8 * 1024 * 1024  # 8 MB
_ALLOWED_CV_EXTS = {
    '.pdf', '.txt', '.md', '.markdown', '.text', '.csv', '.rtf',
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.tiff', '.heic', '.heif',
}

api_bp = Blueprint('api', __name__)

_LEARNER_EVENT_TYPES = frozenset({
    'cv_start', 'cv_parse_failed', 'cv_review', 'cv_apply',
    'cv_studio_open', 'cv_coach', 'cv_edit', 'cv_prefs', 'cv_export',
    'profiler_start', 'profiler_complete', 'profiler_handoff',
    'mindmap_correct', 'mindmap_gap_cta', 'recommendation_click',
    'learning_path_open', 'order_start',
})


@api_bp.route('/api/learner/events', methods=['POST'])
@login_required
def learner_event():
    """Small allowlisted product-funnel event endpoint (no free-text/PII)."""
    data = request.get_json() or {}
    event = (data.get('event') or '').strip()
    if event not in _LEARNER_EVENT_TYPES:
        return jsonify({'success': False, 'error': 'unknown event'}), 400
    raw_meta = data.get('meta') if isinstance(data.get('meta'), dict) else {}
    meta = {
        str(k)[:50]: v for k, v in raw_meta.items()
        if isinstance(v, (bool, int, float)) or (isinstance(v, str) and len(v) <= 120)
    }
    try:
        from app1.memory_store import log_event
        log_event(session.get('sid', 'unknown'), event, extra=meta)
    except Exception as exc:
        current_app.logger.warning('learner event %s: %s', event, exc)
    return jsonify({'success': True})


@api_bp.route('/api/my/manager-goals')
@login_required
def my_manager_goals():
    """"Mål fra din leder": ONLY the HR goals that were explicitly shared with
    this learner (S-4.4). Unshared goals never appear here."""
    user_id, company_id = session.get('user_id'), session.get('company_id')
    if not user_id or not company_id:
        return jsonify({'goals': []})
    try:
        import MySQLdb.cursors
        import goal_service
        import goal_sharing
        conn = current_app.mysql.connection
        goal_sharing.ensure_schema(conn)
        cur = conn.cursor(MySQLdb.cursors.DictCursor)
        try:
            rows = goal_service.shared_hr_goals(cur, company_id, user_id)[:20]
        finally:
            cur.close()
        goals = [{'id': r['id'], 'title': r['title'], 'description': r['description'],
                  'target_date': r['target_date'].isoformat() if r.get('target_date') else None,
                  'status': r['status'], 'progress': float(r['progress']) if r.get('progress') is not None else 0,
                  'note': r.get('share_note')} for r in rows]
        return jsonify({'goals': goals})
    except Exception as e:
        current_app.logger.warning('my_manager_goals failed: %s', e)
        return jsonify({'goals': []})


@api_bp.route('/api/credits')
def get_credits():
    username = session.get('user')
    if not username:
        return jsonify({'credits': 0})
    cur = current_app.mysql.connection.cursor()
    cur.execute("SELECT credits FROM users WHERE username = %s", (username,))
    result = cur.fetchone()
    credits = result['credits'] if result else 0
    return jsonify({'credits': credits})

@api_bp.route('/api/mark-notifications-read', methods=['POST'])
@login_required
def mark_notifications_read():
    user_id = session.get('user')
    data = request.get_json()
    if data and data.get('mark_all'):
        try:
            mysql = current_app.mysql
            cur = mysql.connection.cursor()
            query = "UPDATE notifications SET `read` = 1 WHERE user_id = %s AND `read` = 0"
            cur.execute(query, (user_id,))
            mysql.connection.commit()
            cur.close()
            return jsonify({'success': True})
        except Exception as e:
            current_app.logger.error("Error updating notifications: %s", e)
            return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': False, 'error': 'Ugyldige data.'}), 400

@api_bp.route('/api/notifications')
def get_notifications():
    if 'user' not in session:
        return jsonify({'notifications': []})
    user_id = session.get('user')
    try:
        mysql = current_app.mysql
        cur = mysql.connection.cursor()
        cur.execute("SELECT * FROM notifications WHERE user_id = %s ORDER BY timestamp DESC", (user_id,))
        notifications = cur.fetchall()
        cur.close()
        return jsonify({'notifications': notifications})
    except Exception as e:
        current_app.logger.error("Error fetching notifications: %s", e)
        return jsonify({'notifications': []})

@api_bp.route('/api/notifications/unread_count')
def unread_notifications_count():
    if 'user' not in session:
        return jsonify({'unread_count': 0})
    user_id = session.get('user')
    try:
        import MySQLdb.cursors
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        cur.execute("SELECT COUNT(*) AS unread_count FROM notifications WHERE user_id = %s AND `read` = 0", (user_id,))
        result = cur.fetchone()
        cur.close()
        unread_count = result['unread_count'] if result else 0
        return jsonify({'unread_count': unread_count})
    except Exception as e:
        current_app.logger.error("Error fetching unread notifications count: %s", e)
        return jsonify({'unread_count': 0})


@api_bp.route('/api/notifications/<int:notification_id>/mark_read', methods=['POST'])
@login_required
def mark_notification_read(notification_id):
    user_id = session.get('user')
    try:
         mysql = current_app.mysql
         cur = mysql.connection.cursor()
         from notification_service import mark_read
         mark_read(cur, user_id, notification_id)
         mysql.connection.commit()
         cur.close()
         return jsonify({'success': True})
    except Exception as e:
         current_app.logger.error("Error marking notification as read: %s", e)
         return jsonify({'success': False, 'error': str(e)}), 500

# ── User Profile / CV API ──

@api_bp.route('/api/profile/full')
@login_required
def get_full_profile_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import get_full_profile, ensure_tables
        ensure_tables()
        profile = get_full_profile(username)
        return jsonify({'success': True, 'profile': profile})
    except Exception as e:
        current_app.logger.error("Error fetching full profile: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/skills', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_skills_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import (get_skills, add_skill, remove_skill,
                                          update_skill_level, ensure_tables,
                                          is_valid_skill_level)
        from competency import canonical_skill
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'skills': get_skills(username)})

        data = request.get_json() or {}
        if request.method in ('POST', 'PUT'):
            name = (data.get('skill_name') or '').strip()
            level = data.get('skill_level', 'mellem')
            source = data.get('source', 'manual')
            if not name:
                return jsonify({'success': False, 'error': 'Angiv et kompetencenavn.'}), 400
            # Validate the level up front so the caller gets a real error instead
            # of a silently-rejected ENUM insert that still returned success.
            if not is_valid_skill_level(level):
                return jsonify({'success': False,
                                'error': f'skill_level skal være en af: {", ".join(("begynder","mellem","avanceret","ekspert"))}'}), 400
            canon = canonical_skill(name)
            if request.method == 'PUT':
                # Exact set (the edit affordance) — bypasses add_skill's keep-higher
                # merge so a deliberate downgrade sticks.
                update_skill_level(username, name, level)
                try:
                    from skill_history import record_user_snapshot
                    record_user_snapshot(username, canon, level, source='profile_manual')
                except Exception:
                    pass
                return jsonify({'success': True, 'skill_name': canon, 'message': f'Kompetence "{canon}" opdateret'})
            add_skill(username, name, level, source)
            try:
                from skill_history import record_user_snapshot
                record_user_snapshot(username, canon, level, source='profile_manual')
            except Exception:
                pass
            return jsonify({'success': True, 'skill_name': canon, 'message': f'Kompetence "{canon}" tilføjet'})

        if request.method == 'DELETE':
            name = (data.get('skill_name') or '').strip()
            if not name:
                return jsonify({'success': False, 'error': 'Angiv et kompetencenavn.'}), 400
            removed = remove_skill(username, name)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Skills API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/skill-gaps')
@login_required
def api_skill_gaps():
    """Per-learner skill gaps (current vs target on the canonical 1-5 scale),
    derived from company targets + target role + goals. Powers the profile-page
    gap section + the AI. Degrades to [] so the UI never hard-fails."""
    username = session.get('user')
    try:
        from app1.user_profile_db import ensure_tables
        from competency import compute_skill_gaps
        ensure_tables()
        return jsonify({'success': True, 'gaps': compute_skill_gaps(username)})
    except Exception as e:
        current_app.logger.error("Skill-gaps API error: %s", e)
        return jsonify({'success': True, 'gaps': []})


@api_bp.route('/api/profile/experience', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_experience_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import get_experience, add_experience, remove_experience, update_experience, ensure_tables
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'experience': get_experience(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            title = data.get('title', '').strip()
            if not title:
                return jsonify({'success': False, 'error': 'Angiv en titel.'}), 400
            new_id = add_experience(
                username, title,
                company=data.get('company', ''),
                start_year=data.get('start_year'),
                end_year=data.get('end_year'),
                is_current=data.get('is_current', False),
                description=data.get('description', '')
            )
            return jsonify({'success': True, 'id': new_id})

        if request.method == 'PUT':
            exp_id = data.get('id')
            if not exp_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            fields = {k: v for k, v in data.items() if k != 'id'}
            updated = update_experience(username, exp_id, **fields)
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            exp_id = data.get('id')
            if not exp_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            removed = remove_experience(username, exp_id)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Experience API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/education', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_education_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import get_education, add_education, remove_education, update_education, ensure_tables
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'education': get_education(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            degree = data.get('degree', '').strip()
            if not degree:
                return jsonify({'success': False, 'error': 'Angiv en uddannelse.'}), 400
            new_id = add_education(
                username, degree,
                institution=data.get('institution', ''),
                year_completed=data.get('year_completed'),
                description=data.get('description', '')
            )
            return jsonify({'success': True, 'id': new_id})

        if request.method == 'PUT':
            edu_id = data.get('id')
            if not edu_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            fields = {k: v for k, v in data.items() if k != 'id'}
            updated = update_education(username, edu_id, **fields)
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            edu_id = data.get('id')
            if not edu_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            removed = remove_education(username, edu_id)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Education API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/courses', methods=['GET', 'POST', 'DELETE'])
@login_required
def manage_completed_courses_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import get_completed_courses, add_completed_course, remove_completed_course, ensure_tables
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'courses': get_completed_courses(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            title = data.get('course_title', '').strip()
            if not title:
                return jsonify({'success': False, 'error': 'Angiv et kursusnavn.'}), 400
            add_completed_course(
                username, title,
                course_handle=data.get('course_handle'),
                vendor=data.get('vendor', ''),
                completed_date=data.get('completed_date'),
                certificate_note=data.get('certificate_note')
            )
            return jsonify({'success': True, 'message': f'Course "{title}" added'})

        if request.method == 'DELETE':
            title = data.get('course_title', '').strip()
            if not title:
                return jsonify({'success': False, 'error': 'Angiv et kursusnavn.'}), 400
            removed = remove_completed_course(username, title)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Courses API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/summary', methods=['GET', 'POST'])
@login_required
def manage_profile_summary_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import get_profile_summary, update_profile_summary, ensure_tables
        ensure_tables()

        if request.method == 'GET':
            summary = get_profile_summary(username)
            return jsonify({'success': True, 'summary': summary or {}})

        data = request.get_json() or {}
        update_profile_summary(username, **data)
        return jsonify({'success': True, 'message': 'Profile summary updated'})
    except Exception as e:
        current_app.logger.error("Profile summary API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/completeness', methods=['GET'])
@login_required
def get_profile_completeness_api():
    """Unified, depth-aware profile completeness — the single source of truth
    consumed by the profile page, employee home, profiler ring and mind-map so
    the same profile never shows a different % on different surfaces."""
    username = session.get('user')
    try:
        from app1.user_profile_db import profile_completeness, ensure_tables
        ensure_tables()
        return jsonify({'success': True, 'completeness': profile_completeness(username)})
    except Exception as e:
        current_app.logger.error("Profile completeness API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/learning-paths', methods=['GET'])
@login_required
def get_profile_learning_paths_api():
    """The user's saved, AI-built learning paths (shown on the profile page)."""
    username = session.get('user')
    try:
        from app1.user_profile_db import get_learning_paths, ensure_tables
        ensure_tables()
        return jsonify({'success': True, 'learning_paths': get_learning_paths(username, limit=10)})
    except Exception as e:
        current_app.logger.error("Profile learning-paths API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/learning-paths/<int:path_id>/status', methods=['POST'])
@login_required
def update_profile_learning_path_status_api(path_id):
    """Update learning path status (aktiv, fuldfoert, arkiveret)."""
    username = session.get('user')
    data = request.get_json() or {}
    status = data.get('status')
    if status not in ('aktiv', 'fuldfoert', 'arkiveret'):
        return jsonify({'success': False, 'error': 'Ugyldig status. Skal være aktiv, fuldfoert eller arkiveret.'}), 400
    try:
        from app1.user_profile_db import update_learning_path_status, ensure_tables
        ensure_tables()
        ok = update_learning_path_status(username, path_id, status)
        if not ok:
            return jsonify({'success': False, 'error': 'Læringsstien blev ikke fundet'}), 404
        return jsonify({'success': True, 'path_id': path_id, 'status': status})
    except Exception as e:
        current_app.logger.error("Learning-path status API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/learning-paths/<int:path_id>/step', methods=['POST'])
@login_required
def toggle_profile_learning_path_step_api(path_id):
    """Toggle or set completion of a step in a learning path."""
    username = session.get('user')
    data = request.get_json() or {}
    step_order = data.get('step_order') or data.get('step') or data.get('order')
    if step_order is None:
        return jsonify({'success': False, 'error': 'step_order kræves'}), 400
    done = data.get('done')
    try:
        from app1.user_profile_db import toggle_learning_path_step, ensure_tables
        ensure_tables()
        path = toggle_learning_path_step(username, path_id, step_order, done=done)
        if not path:
            return jsonify({'success': False, 'error': 'Læringsstien eller trinnet blev ikke fundet'}), 404
        return jsonify({'success': True, 'path': path})
    except Exception as e:
        current_app.logger.error("Learning-path step toggle API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/learning-paths/<int:path_id>', methods=['DELETE'])
@login_required
def delete_profile_learning_path_api(path_id):
    """Archive a learning path."""
    username = session.get('user')
    try:
        from app1.user_profile_db import delete_learning_path, ensure_tables
        ensure_tables()
        ok = delete_learning_path(username, path_id)
        if not ok:
            return jsonify({'success': False, 'error': 'Læringsstien blev ikke fundet'}), 404
        return jsonify({'success': True, 'path_id': path_id, 'deleted': True})
    except Exception as e:
        current_app.logger.error("Learning-path delete API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/certifications', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_certifications_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import (
            get_certifications, add_certification, remove_certification,
            update_certification, ensure_tables
        )
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'certifications': get_certifications(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            name = (data.get('name') or '').strip()
            if not name:
                return jsonify({'success': False, 'error': 'Angiv et navn.'}), 400
            new_id = add_certification(
                username, name,
                issuer=data.get('issuer', ''),
                issue_date=data.get('issue_date'),
                expiry_date=data.get('expiry_date'),
                credential_id=data.get('credential_id'),
                credential_url=data.get('credential_url'),
                source=data.get('source', 'manual'),
            )
            return jsonify({'success': True, 'id': new_id})

        if request.method == 'PUT':
            cert_id = data.get('id')
            if not cert_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            fields = {k: v for k, v in data.items() if k != 'id'}
            updated = update_certification(username, cert_id, **fields)
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            cert_id = data.get('id')
            if not cert_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            removed = remove_certification(username, cert_id)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Certifications API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/languages', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_languages_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import (
            get_languages, add_language, remove_language, update_language_level, ensure_tables
        )
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'languages': get_languages(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            language = (data.get('language') or '').strip()
            if not language:
                return jsonify({'success': False, 'error': 'Angiv et sprog.'}), 400
            add_language(username, language,
                         proficiency=data.get('proficiency', 'mellem'),
                         source=data.get('source', 'manual'))
            return jsonify({'success': True, 'message': f'Language "{language}" added'})

        if request.method == 'PUT':
            language = (data.get('language') or '').strip()
            level = (data.get('proficiency') or '').strip()
            if not language or not level:
                return jsonify({'success': False, 'error': 'Angiv sprog og niveau.'}), 400
            updated = update_language_level(username, language, level)
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            language = (data.get('language') or '').strip()
            if not language:
                return jsonify({'success': False, 'error': 'Angiv et sprog.'}), 400
            removed = remove_language(username, language)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Languages API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/links', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_portfolio_links_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import (
            get_portfolio_links, add_portfolio_link, update_portfolio_link,
            remove_portfolio_link, ensure_tables
        )
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'links': get_portfolio_links(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            url = (data.get('url') or '').strip()
            if not url:
                return jsonify({'success': False, 'error': 'Angiv et link.'}), 400
            new_id = add_portfolio_link(username, data.get('label', ''), url, kind=data.get('kind'))
            return jsonify({'success': True, 'id': new_id})

        if request.method == 'PUT':
            link_id = data.get('id')
            if not link_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            updated = update_portfolio_link(username, link_id, label=data.get('label'),
                                            url=data.get('url'), kind=data.get('kind'))
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            link_id = data.get('id')
            if not link_id:
                return jsonify({'success': False, 'error': 'Et id mangler.'}), 400
            removed = remove_portfolio_link(username, link_id)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Portfolio links API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/profile/memories', methods=['GET', 'POST', 'PUT', 'DELETE'])
@login_required
def manage_memories_api():
    username = session.get('user')
    try:
        from app1.user_profile_db import (
            get_memories, add_memory, update_memory, remove_memory, ensure_tables
        )
        ensure_tables()

        if request.method == 'GET':
            return jsonify({'success': True, 'memories': get_memories(username)})

        data = request.get_json() or {}
        if request.method == 'POST':
            label = (data.get('label') or '').strip()
            if not label:
                return jsonify({'success': False, 'error': 'Angiv en betegnelse.'}), 400
            new_id = add_memory(
                username, label,
                category=data.get('category', 'andet'),
                detail=data.get('detail'),
                source=data.get('source', 'user'),
                confidence=data.get('confidence', 1.0),
            )
            return jsonify({'success': True, 'id': new_id})

        if request.method == 'PUT':
            try:
                mem_id = int(data.get('id'))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Et gyldigt id mangler.'}), 400
            fields = {k: v for k, v in data.items() if k != 'id'}
            updated = update_memory(username, mem_id, **fields)
            return jsonify({'success': True, 'updated': updated})

        if request.method == 'DELETE':
            try:
                mem_id = int(data.get('id'))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'error': 'Et gyldigt id mangler.'}), 400
            removed = remove_memory(username, mem_id)
            return jsonify({'success': True, 'removed': removed})
    except Exception as e:
        current_app.logger.error("Memories API error: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


class _CvFileShim:
    """Decouples the parse thread from the (dying) request: holds the raw bytes
    so cv_ingest.extract_text — which reads `.stream`/`.read()` + `.filename` —
    works inside a daemon thread after the request context is gone."""
    def __init__(self, data, name):
        self.filename = name
        self.stream = _cv_io.BytesIO(data)

    def read(self):
        return self.stream.read()


def _cv_job_key(username, session_id):
    """Bind browser-generated parse ids to the authenticated user."""
    raw = f"{username or ''}\0{session_id or ''}".encode("utf-8", "ignore")
    return _cv_hashlib.sha256(raw).hexdigest()


@api_bp.route('/api/cv/parse', methods=['POST'])
@login_required
def api_cv_parse():
    """Receive a CV file/text, parse it asynchronously, store the result in the
    durable cross-worker store keyed by session_id."""
    import cv_parse_store

    session_id = request.form.get('session_id', '')
    if not session_id:
        return jsonify({'success': False, 'error': 'Samtalen mangler et id.'}), 400
    username = session.get('user')
    job_key = _cv_job_key(username, session_id)
    file = request.files.get('cv')
    text_input = request.form.get('cv_text', '') or ''

    raw, filename = b'', ''
    if file and getattr(file, 'filename', ''):
        filename = file.filename
        ext = ('.' + filename.rsplit('.', 1)[-1].lower()) if '.' in filename else ''
        if ext and ext not in _ALLOWED_CV_EXTS:
            return jsonify({'success': False,
                            'error': 'Filtypen understøttes ikke. Brug PDF, billede (JPG/PNG) eller tekst.'}), 400
        try:
            file.stream.seek(0)
        except Exception:
            pass
        raw = file.read(_MAX_CV_BYTES + 1) or b''
        if len(raw) > _MAX_CV_BYTES:
            return jsonify({'success': False, 'error': 'Filen er for stor (maks 8 MB).'}), 413
        # S-5.5: the extension is the client's claim; the bytes must agree with it.
        import upload_guard
        if not upload_guard.looks_like(raw, ext):
            return jsonify({'success': False,
                            'error': 'Filens indhold passer ikke til filtypen. Brug en ægte PDF, et billede eller ren tekst.'}), 400
    elif not text_input.strip():
        return jsonify({'success': False, 'error': 'Ingen fil eller tekst modtaget.'}), 400

    cv_parse_store.start(job_key, "extracting")
    app = current_app._get_current_object()

    def _run():
        # A raw daemon thread has no Flask context — push one so the DB-backed
        # store (and any current_app use) works on this worker.
        with app.app_context():
            try:
                from cv_ingest import extract_text, parse_profile_from_text
                if raw:
                    text, hint = extract_text(_CvFileShim(raw, filename))
                else:
                    text, hint = text_input, ''
                cv_parse_store.progress(job_key, "reading")
                proposal = parse_profile_from_text(
                    text,
                    progress_callback=lambda stage: cv_parse_store.progress(job_key, stage),
                ) if (text or '').strip() else {}
                cv_parse_store.finish(job_key, {'proposal': proposal, 'hint': hint})
            except Exception as exc:
                try:
                    app.logger.error('cv parse error: %s', exc)
                except Exception:
                    pass
                cv_parse_store.finish(job_key, {
                    'error': 'CV’et kunne ikke analyseres. Prøv igen eller indsæt teksten direkte.',
                    'proposal': {},
                })

    _cv_thread.Thread(target=_run, daemon=True).start()
    return jsonify({'success': True})


@api_bp.route('/api/cv/parse-stream')
@login_required
def api_cv_parse_stream():
    """SSE stream of CV parse progress, then the final proposal JSON.

    Stage labels advance on a gentle schedule for UX, but COMPLETION is driven
    off the real job result in the durable store (so it works even when the
    parse thread ran on a different gunicorn worker — the bug this fixes)."""
    import cv_parse_store
    session_id = request.args.get('session_id', '')
    if not session_id:
        return jsonify({'success': False, 'error': 'Samtalen mangler et id.'}), 400
    job_key = _cv_job_key(session.get('user'), session_id)
    stage_labels = {
        'extracting': 'Udtrækker tekst',
        'reading': 'Læser CV',
        'analysing': 'Analyserer',
        'ready': 'Foreslår profil',
    }

    def generate():
        t0 = _cv_time.time()
        last_stage = None
        while _cv_time.time() - t0 < 90:
            state = cv_parse_store.read_state(job_key)
            if state is not None:
                stage = state.get('stage') or 'extracting'
                if stage != last_stage:
                    yield f"event: stage\ndata: {stage_labels.get(stage, stage)}\n\n"
                    last_stage = stage
            if state and state.get('status') == 'done':
                result = state.get('result') or {}
                if result.get('error'):
                    yield f"event: error\ndata: {result['error']}\n\n"
                else:
                    payload = {'proposal': result.get('proposal') or {}, 'hint': result.get('hint') or ''}
                    yield f"event: result\ndata: {json.dumps(payload)}\n\n"
                cv_parse_store.discard(job_key)
                return

            _cv_time.sleep(0.5)
            yield ': ping\n\n'

        cv_parse_store.discard(job_key)
        yield "event: error\ndata: timeout\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


# Map every skill-level vocabulary onto the canonical set user_profile_db
# understands ({begynder, mellem, avanceret, ekspert}). Keyed lowercase and
# looked up case-insensitively, so it accepts BOTH the 3D portal's display
# labels (Begynder/Øvet/Erfaren/Ekspert/Specialist) AND the cv_ingest parser's
# canonical lowercase output (begynder/mellem/avanceret/ekspert) — the parser
# path previously missed every key and silently defaulted to 'avanceret'.
_SKILL_LEVEL_MAP = {
    # 3D-portal display labels
    'begynder': 'begynder', 'øvet': 'mellem', 'erfaren': 'avanceret',
    'ekspert': 'ekspert', 'specialist': 'ekspert',
    # parser canonical (pass-through)
    'mellem': 'mellem', 'avanceret': 'avanceret',
    # English fallbacks
    'beginner': 'begynder', 'intermediate': 'mellem',
    'advanced': 'avanceret', 'expert': 'ekspert',
}
# Same idea for language proficiency → {begynder, mellem, flydende, modersmaal}.
_LANG_PROF_MAP = {
    # 3D-portal display labels
    'grundlæggende': 'begynder', 'professionelt': 'flydende',
    'flydende': 'flydende', 'modersmål': 'modersmaal',
    # parser canonical (pass-through)
    'begynder': 'begynder', 'mellem': 'mellem', 'modersmaal': 'modersmaal',
    # English fallbacks
    'basic': 'begynder', 'fluent': 'flydende', 'native': 'modersmaal',
}


def _parse_year(val):
    if not val:
        return None
    s = str(val).strip()
    for part in s.replace('–', '-').split('-'):
        part = part.strip()
        if part.isdigit() and len(part) == 4:
            return int(part)
    return None


@api_bp.route('/api/cv/summary', methods=['GET'])
@login_required
def api_cv_summary():
    """Compact CV status for cards (profile page, home): counts, top skills, gaps,
    completeness and the CV studio's quality score. Built by cv_service."""
    try:
        import cv_service
        from app1.user_profile_db import get_full_profile, profile_completeness, ensure_tables
        ensure_tables()
        username = session.get('user')
        profile = get_full_profile(username) or {}
        completeness = profile_completeness(username, profile=profile)
        cv, quality = cv_service.build_for_session(profile=profile)
        stats = cv['stats']
        fit = cv.get('fit') or {}
        return jsonify({
            'success': True,
            'has_cv': cv['has_content'],
            'summary': {
                'target_role': cv['target_role'],
                'bio': cv['summary'],
                'headline': cv['headline'],
                'skills_count': stats['skills'],
                'experience_count': stats['roles'],
                'education_count': len(cv['education']),
                'certifications_count': stats['certifications'],
                'courses_count': stats['courses'],
                'languages_count': stats['languages'],
                'years': stats['years'],
                'verified_count': stats['verified_courses'] + stats['evidenced_skills'],
                'in_progress_count': stats['in_progress'],
                'top_skills': [{'name': s['name'], 'level': s['level'], 'verified': bool(s['evidence'])}
                               for s in cv['skills'][:8]],
                'recent_experience': [{
                    'title': e['title'], 'company': e['company'], 'start_year': e['start_year'],
                    'end_year': e['end_year'], 'is_current': e['is_current'], 'description': e['description'],
                } for e in cv['experience'][:5]],
                'top_gaps': fit.get('gaps') or [],
                'fit_pct': fit.get('pct'),
                'quality': {'score': quality['score'], 'grade': quality['grade'],
                            'top': [{'key': c['key'], 'label': c['label'], 'advice': c['advice']}
                                    for c in quality['top']]},
                'completeness_pct': completeness.get('pct', 0),
                'completeness_weighted_pct': completeness.get('weighted_pct', 0),
                'sections': completeness.get('sections', []),
            }
        })
    except Exception as exc:
        current_app.logger.error("api_cv_summary error: %s", exc)
        return jsonify({'success': False, 'error': 'CV-oversigten kunne ikke hentes.'}), 500


@api_bp.route('/api/cv/document', methods=['GET'])
@login_required
def api_cv_document():
    """The whole CV for the studio: structured data, quality analysis and the
    rendered document (same partial as the print view), so edits refresh live.
    ``?prefs=<json>`` previews layout choices without reading the stored ones."""
    try:
        import cv_service
        from flask import render_template
        raw = request.args.get('prefs')
        cv, quality = cv_service.build_for_session(prefs=cv_service.normalise_prefs(raw) if raw else None)
        html = render_template('fm/_cv_document.html', cv=cv, editable=True,
                               sections=cv_service.visible_sections(cv), labels=cv_service.SECTION_LABELS)
        return jsonify({'success': True, 'cv': cv, 'quality': quality, 'html': html})
    except Exception as exc:
        current_app.logger.error("api_cv_document error: %s", exc)
        return jsonify({'success': False, 'error': 'CV\'et kunne ikke hentes.'}), 500


@api_bp.route('/api/cv/prefs', methods=['POST'])
@login_required
def api_cv_prefs():
    """Save the studio's layout choices (template, hidden sections, targeting)."""
    import cv_service
    prefs, saved = cv_service.save_prefs(session.get('user'), request.get_json(silent=True) or {})
    return jsonify({'success': saved, 'prefs': prefs}), (200 if saved else 503)


@api_bp.route('/api/cv/improve', methods=['POST'])
@login_required
def api_cv_improve():
    """Return a non-destructive, source-grounded CV section suggestion.

    ``content`` is the text/item being worked on (the import review sends it). The CV
    studio may instead send ``id`` (an experience row) or nothing (summary/headline):
    the stored row is then read server-side, scoped to the session user."""
    data = request.get_json() or {}
    section = (data.get('section') or '').strip().lower()
    content = data.get('content')
    try:
        from cv_ingest import COACH_SECTIONS, improve_cv_section
        if section not in COACH_SECTIONS:
            return jsonify({'success': False, 'error': 'Ukendt CV-sektion.'}), 400
        from app1.user_profile_db import get_full_profile, ensure_tables
        from competency import compute_skill_gaps
        ensure_tables()
        username = session.get('user')
        profile = get_full_profile(username) or {}
        if not content:
            if section == 'summary':
                content = profile.get('bio') or ''
            elif section == 'experience' and data.get('id') is not None:
                content = next((dict(e) for e in profile.get('experience') or []
                                if str(e.get('id')) == str(data.get('id'))), None)
                if content:
                    content.pop('id', None)
            elif section == 'headline':
                content = {
                    'headline': profile.get('headline') or '',
                    'bio': (profile.get('bio') or '')[:800],
                    'experience': [{'title': e.get('title'), 'company': e.get('company'),
                                    'start_year': e.get('start_year'), 'is_current': e.get('is_current')}
                                   for e in (profile.get('experience') or [])[:4]],
                    'skills': [s.get('name') for s in (profile.get('skills') or [])[:10]],
                }
        if not content:
            return jsonify({'success': False, 'error': 'Der er ikke noget at forbedre endnu. Skriv et udkast først.'}), 400
        suggestion = improve_cv_section(
            section,
            content,
            target_role=profile.get('target_role') or '',
            gaps=compute_skill_gaps(username, profile=profile),
        )
        if not suggestion:
            return jsonify({
                'success': False,
                'error': 'CV-coachen kunne ikke lave et sikkert forslag lige nu.',
            }), 503
        return jsonify({'success': True, 'section': section, **suggestion})
    except Exception as exc:
        current_app.logger.error('cv improve: %s', exc)
        return jsonify({'success': False, 'error': 'CV-coachen er midlertidigt utilgængelig.'}), 500


@api_bp.route('/api/cv/apply', methods=['POST'])
@login_required
def api_cv_apply():
    """Apply reviewed CV items and report created/merged/skipped/failed rows."""
    payload, status = apply_cv_items(session.get('user'), request.get_json() or {})
    return jsonify(payload), status


def apply_cv_items(username, data):
    """THE one CV-apply path (N-1.4). The JSON endpoint and the no-JS form
    fallback (``/profil-upload/apply``) both call this, so skill-history
    snapshots, conflict handling and outcomes are identical.

    ``data`` = {accepted: [{type, ...}], summary, conflict_mode}. Returns
    ``(payload_dict, http_status)``.
    """
    accepted = data.get('accepted', [])
    conflict_mode = data.get('conflict_mode', 'merge')
    if conflict_mode not in ('merge', 'replace', 'keep'):
        return {'success': False, 'error': 'conflict_mode must be merge, replace, or keep'}, 400

    try:
        from app1.user_profile_db import (
            add_skill, add_experience, add_education, add_completed_course,
            add_certification, add_language, ensure_tables, get_full_profile,
            update_skill_level, update_experience, update_education,
            update_certification, update_language_level, update_profile_summary,
        )
        from competency import canonical_skill
        ensure_tables()
        counts = {k: 0 for k in ('skills', 'experience', 'education', 'courses',
                                 'certifications', 'languages')}
        outcomes = {k: 0 for k in ('created', 'updated', 'merged', 'skipped', 'failed')}
        errors = []
        existing = get_full_profile(username) or {}
        skills = {canonical_skill(s.get('name')).casefold(): s for s in existing.get('skills', []) if s.get('name')}
        experience = {
            ((e.get('title') or '').casefold(), (e.get('company') or '').casefold()): e
            for e in existing.get('experience', [])
        }
        education = {
            ((e.get('degree') or '').casefold(), (e.get('institution') or '').casefold()): e
            for e in existing.get('education', [])
        }
        certifications = {
            ((c.get('name') or '').casefold(), (c.get('issuer') or '').casefold()): c
            for c in existing.get('certifications', [])
        }
        courses = {
            (c.get('title') or '').casefold(): c
            for c in existing.get('completed_courses', [])
        }
        languages = {(l.get('language') or '').casefold(): l for l in existing.get('languages', [])}

        summary = (data.get('summary') or '').strip()
        if summary:
            old_bio = (existing.get('bio') or '').strip()
            if old_bio and conflict_mode == 'keep':
                outcomes['skipped'] += 1
            elif old_bio and conflict_mode == 'merge' and summary.casefold() not in old_bio.casefold():
                update_profile_summary(username, bio=(old_bio + '\n\n' + summary)[:4000])
                outcomes['merged'] += 1
            else:
                update_profile_summary(username, bio=summary[:4000])
                outcomes['updated' if old_bio else 'created'] += 1

        for item in accepted:
            kind = item.get('type', '')
            try:
                if kind == 'skill':
                    name = (item.get('name') or '').strip()
                    if not name:
                        continue
                    level = _SKILL_LEVEL_MAP.get((item.get('level') or '').strip().lower(), 'mellem')
                    key = canonical_skill(name).casefold()
                    current = skills.get(key)
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    if current and conflict_mode == 'replace':
                        update_skill_level(username, current['name'], level)
                        outcomes['updated'] += 1
                    elif current:
                        add_skill(username, name, level, source='cv_upload')
                        outcomes['merged'] += 1
                    else:
                        add_skill(username, name, level, source='cv_upload')
                        outcomes['created'] += 1
                    skills[key] = {'name': canonical_skill(name), 'level': level}
                    try:
                        from skill_history import record_user_snapshot
                        record_user_snapshot(username, canonical_skill(name), level, source='cv_upload')
                    except Exception:
                        pass
                    counts['skills'] += 1
                elif kind == 'experience':
                    title = (item.get('title') or '').strip()
                    company = (item.get('company') or '').strip()
                    if not title and not company:
                        continue
                    key = (title.casefold(), company.casefold())
                    current = experience.get(key)
                    fields = {
                        'title': title or company,
                        'company': company,
                        'start_year': item.get('start_year') or _parse_year(item.get('years')),
                        'end_year': item.get('end_year'),
                        'is_current': bool(item.get('is_current')),
                        'description': (item.get('description') or '').strip(),
                    }
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    if current:
                        if conflict_mode == 'merge':
                            fields = {k: (current.get(k) if current.get(k) not in (None, '') else v) for k, v in fields.items()}
                            outcomes['merged'] += 1
                        else:
                            outcomes['updated'] += 1
                        update_experience(username, current['id'], **fields)
                    else:
                        new_id = add_experience(username, **fields)
                        fields['id'] = new_id
                        outcomes['created'] += 1
                    experience[key] = fields
                    counts['experience'] += 1
                elif kind == 'education':
                    degree = (item.get('degree') or '').strip()
                    institution = (item.get('institution') or '').strip()
                    if not degree and not institution:
                        continue
                    key = (degree.casefold(), institution.casefold())
                    current = education.get(key)
                    fields = {
                        'degree': degree or institution,
                        'institution': institution,
                        'year_completed': _parse_year(item.get('year') or item.get('year_completed')),
                        'description': (item.get('description') or '').strip(),
                    }
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    if current:
                        if conflict_mode == 'merge':
                            fields = {k: (current.get(k) if current.get(k) not in (None, '') else v) for k, v in fields.items()}
                            outcomes['merged'] += 1
                        else:
                            outcomes['updated'] += 1
                        update_education(username, current['id'], **fields)
                    else:
                        new_id = add_education(username, **fields)
                        fields['id'] = new_id
                        outcomes['created'] += 1
                    education[key] = fields
                    counts['education'] += 1
                elif kind in ('courses', 'course'):
                    title = (item.get('title') or item.get('course_title') or '').strip()
                    if not title:
                        continue
                    key = title.casefold()
                    current = courses.get(key)
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    fields = {
                        'vendor': (item.get('vendor') or '').strip(),
                        'completed_date': (item.get('completed_date') or item.get('year') or '').strip() or None,
                    }
                    if current and conflict_mode == 'merge':
                        # add_completed_course upserts on (username, title), so a
                        # merge must carry the stored values forward itself.
                        fields = {k: (current.get(k) if current.get(k) not in (None, '') else v)
                                  for k, v in fields.items()}
                        outcomes['merged'] += 1
                    elif current:
                        outcomes['updated'] += 1
                    else:
                        outcomes['created'] += 1
                    add_completed_course(username, course_title=title, **fields)
                    courses[key] = dict(fields, title=title)
                    counts['courses'] += 1
                elif kind == 'certifications':
                    name = (item.get('name') or '').strip()
                    if not name:
                        continue
                    issuer = (item.get('issuer') or '').strip()
                    key = (name.casefold(), issuer.casefold())
                    current = certifications.get(key)
                    fields = {
                        'name': name, 'issuer': issuer,
                        'issue_date': item.get('issue_date') or None,
                        'expiry_date': item.get('expiry_date') or None,
                    }
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    if current:
                        if conflict_mode == 'merge':
                            fields = {k: (current.get(k) if current.get(k) not in (None, '') else v) for k, v in fields.items()}
                            outcomes['merged'] += 1
                        else:
                            outcomes['updated'] += 1
                        update_certification(username, current['id'], **fields)
                    else:
                        new_id = add_certification(username, source='cv_upload', **fields)
                        fields['id'] = new_id
                        outcomes['created'] += 1
                    certifications[key] = fields
                    counts['certifications'] += 1
                elif kind == 'languages':
                    language = (item.get('language') or '').strip()
                    if not language:
                        continue
                    proficiency = _LANG_PROF_MAP.get((item.get('proficiency') or '').strip().lower(), 'mellem')
                    key = language.casefold()
                    current = languages.get(key)
                    if current and conflict_mode == 'keep':
                        outcomes['skipped'] += 1
                        continue
                    if current and conflict_mode == 'replace':
                        update_language_level(username, current['language'], proficiency)
                        outcomes['updated'] += 1
                    elif current:
                        lang_scores = {'begynder': 1, 'mellem': 2, 'flydende': 3, 'modersmaal': 4}
                        best = proficiency if lang_scores[proficiency] >= lang_scores.get(current.get('proficiency'), 0) else current['proficiency']
                        update_language_level(username, current['language'], best)
                        outcomes['merged'] += 1
                    else:
                        add_language(username, language, proficiency=proficiency, source='cv_upload')
                        outcomes['created'] += 1
                    languages[key] = {'language': language, 'proficiency': proficiency}
                    counts['languages'] += 1
            except Exception as exc:
                current_app.logger.warning('cv apply item %s: %s', kind, exc)
                outcomes['failed'] += 1
                errors.append({'type': kind or 'unknown', 'label': item.get('name') or item.get('title') or item.get('degree') or item.get('language') or '', 'error': 'Kunne ikke gemmes'})

        career_action = {}
        try:
            from competency import compute_skill_gaps
            updated_profile = get_full_profile(username)
            top_gaps = compute_skill_gaps(username, profile=updated_profile)[:3]
            career_action = {
                'target_role': updated_profile.get('target_role') or '',
                'strongest_evidence': [s.get('name') for s in (updated_profile.get('skills') or [])[:5] if s.get('name')],
                'top_gaps': top_gaps,
                'next_action': 'recommend_for_profile' if top_gaps else 'review_profile',
            }
        except Exception:
            career_action = {}

        # N-5.1: tell the assistants a CV was just applied, so the profiler does not
        # ask for what is now on the profile.
        try:
            if sum(counts.values()) > 0:
                import time as _time
                session['cv_applied'] = {
                    't': int(_time.time()), 'counts': counts,
                    'gaps': [g.get('skill') for g in (career_action.get('top_gaps') or []) if g.get('skill')],
                }
        except Exception:
            pass
        return {
            'success': outcomes['failed'] == 0,
            'partial_success': outcomes['failed'] > 0 and sum(counts.values()) > 0,
            'saved': counts,
            'outcomes': outcomes,
            'errors': errors,
            'career_action': career_action,
        }, (207 if outcomes['failed'] else 200)
    except Exception as exc:
        current_app.logger.error('cv apply: %s', exc)
        return {'success': False, 'error': str(exc)}, 500


@api_bp.route('/api/profile/mindmap')
@login_required
def get_mindmap_api():
    """Graph data for the Mind-Map page: a root -> category -> fact tree built
    from the structured profile, the atomic user_memories, and the rolling
    conversation summary. Strictly scoped to the logged-in user.
    """
    username = session.get('user')
    try:
        return jsonify(mindmap_payload(username))
    except Exception as e:
        current_app.logger.error("Mindmap API error: %s", e)
        # 500 status (correct REST), but still include a usable root node so the
        # client degrades to an empty-but-valid graph rather than a hard error.
        # The message is shown on the retry card: Danish, never the exception.
        return jsonify({'success': False, 'error': 'Mind-Map kunne ikke hentes lige nu.',
                        'nodes': [{'id': 'root', 'label': username or 'Dig', 'type': 'root', 'category': 'root'}],
                        'edges': []}), 500


@api_bp.route('/api/profile/workspace')
@login_required
def profile_workspace_api():
    """The shared AI-workspace summary for the learner AI surfaces (chat and
    profiler status, profile page): completeness (depth-aware ``weighted_pct``
    plus the need-driven ``unlocked`` / ``next_help``) and the same counts the
    Mind-Map shows. Built by ``mindmap_payload`` so the numbers cannot drift;
    skips the per-skill gap lookup and does not return the graph.
    """
    username = session.get('user')
    try:
        data = mindmap_payload(username, with_gaps=False)
        return jsonify({'success': True, 'completeness': data['completeness'], 'counts': data['counts']})
    except Exception as e:
        current_app.logger.error("Workspace API error: %s", e)
        return jsonify({'success': False, 'error': 'Profiloverblikket kunne ikke hentes lige nu.'}), 500


def mindmap_payload(username, with_gaps=True):
    """Build the Mind-Map graph for ``username``: ``{success, nodes, edges,
    completeness, counts}``. ``with_gaps=False`` skips the per-skill gap lookup
    (company targets), which only the graph inspector needs. Raises on DB errors.
    """

    def _iso(v):
        try:
            return v.isoformat()
        except Exception:
            return str(v) if v else None

    from app1.user_profile_db import (
        get_full_profile, get_memories, profile_completeness,
        load_conversation_summary, _MEMORY_CATEGORY_LABELS, ensure_tables
    )
    from competency import (compute_skill_gaps, level_to_score,
                             skill_category as _skill_cat, canonical_skill)
    ensure_tables()
    profile = get_full_profile(username)
    memories = get_memories(username)
    completeness = profile_completeness(username, profile=profile)
    # Per-skill gap lookup (company targets + target role + goals, 1-5 scale)
    # so the inspector can flag which skills sit below their target.
    try:
        _gap_by_key = ({g['skill'].lower(): g for g in compute_skill_gaps(username, profile=profile)}
                       if with_gaps else {})
    except Exception:
        _gap_by_key = {}
    # Cross-session memory now lives in the per-surface digests
    # (user_conversation_summaries); the legacy user_conversations.summary is
    # only a fallback for users who haven't chatted since the migration.
    summary = ""
    try:
        from app1 import conversation_state as _conv_state
        summary = "\n\n".join(
            s for s in (_conv_state.load_mode_summary(username, "profiler"),
                        _conv_state.load_mode_summary(username, "chat")) if s
        )
    except Exception:
        summary = ""
    if not summary:
        try:
            summary = load_conversation_summary(username)
        except Exception:
            summary = ""

    nodes = [{'id': 'root', 'label': username, 'type': 'root', 'category': 'root'}]
    edges = []

    def add_branch(branch_id, label, icon):
        nodes.append({'id': branch_id, 'label': label, 'type': 'branch',
                      'category': branch_id, 'icon': icon})
        edges.append({'source': 'root', 'target': branch_id})

    def add_leaf(branch_id, leaf_id, label, meta):
        nodes.append({'id': leaf_id, 'label': label, 'type': 'leaf',
                      'category': branch_id, 'meta': meta})
        edges.append({'source': branch_id, 'target': leaf_id})

    def stable_text_id(prefix, value):
        digest = _cv_hashlib.sha1(str(value or '').casefold().encode('utf-8')).hexdigest()[:12]
        return f'{prefix}:{digest}'

    # Structured profile branches.
    if profile.get('headline') or profile.get('bio') or profile.get('preferred_format') or profile.get('preferred_location'):
        add_branch('om', 'Om mig', 'user')
        if profile.get('headline'):
            add_leaf('om', 'om:headline', profile['headline'], {'source': 'profil', 'kind': 'Overskrift'})
        if profile.get('bio'):
            add_leaf('om', 'om:bio', (profile['bio'] or '')[:80], {'source': 'profil', 'kind': 'Bio', 'detail': profile['bio']})
        pref = ' · '.join([x for x in [profile.get('preferred_format'), profile.get('preferred_location'), profile.get('budget_range')] if x])
        if pref:
            add_leaf('om', 'om:pref', pref, {'source': 'profil', 'kind': 'Præferencer'})

    skills = profile.get('skills') or []
    if skills:
        add_branch('kompetencer', 'Kompetencer', 'layer-group')
        for i, s in enumerate(skills):
            name = s.get('name', '')
            lvl = s.get('level')
            meta = {'source': 'profil', 'kind': 'Kompetence', 'level': lvl,
                    'level_score': level_to_score(lvl),
                    'skill_category': s.get('category') or _skill_cat(name),
                    'entity_type': 'skill', 'entity_id': s.get('id'),
                    'profile_section': 'skills'}
            g = _gap_by_key.get(canonical_skill(name).lower())
            if g:
                meta['gap'] = {'target_label': g['target_label'],
                               'target_score': g['target_level'],
                               'priority': g['priority'], 'source': g['source']}
            add_leaf('kompetencer', f"skill:{s.get('id')}" if s.get('id') else stable_text_id('skill', name), name, meta)

    exp = profile.get('experience') or []
    if exp:
        add_branch('erfaring', 'Erfaring', 'briefcase')
        for e in exp:
            lbl = e.get('title') or ''
            if e.get('company'):
                lbl += f" @ {e['company']}"
            add_leaf('erfaring', f"exp:{e.get('id')}", lbl, {
                'source': 'profil', 'kind': 'Erfaring',
                'title': e.get('title'), 'company': e.get('company'),
                'start_year': e.get('start_year'), 'end_year': e.get('end_year'),
                'is_current': bool(e.get('is_current')),
                'detail': e.get('description') or '',
                'entity_type': 'experience', 'entity_id': e.get('id'),
                'profile_section': 'experience'})

    edu = profile.get('education') or []
    if edu:
        add_branch('uddannelse', 'Uddannelse', 'graduation-cap')
        for e in edu:
            add_leaf('uddannelse', f"edu:{e.get('id')}", e.get('degree', ''), {
                'source': 'profil', 'kind': 'Uddannelse',
                'institution': e.get('institution'),
                'year': e.get('year_completed'),
                'detail': e.get('description') or '',
                'entity_type': 'education', 'entity_id': e.get('id'),
                'profile_section': 'education'})

    certs = profile.get('certifications') or []
    if certs:
        add_branch('certificeringer', 'Certificeringer', 'shield-halved')
        for c in certs:
            add_leaf('certificeringer', f"cert:{c.get('id')}", c.get('name', ''), {
                'source': 'profil', 'kind': 'Certificering',
                'issuer': c.get('issuer'),
                'issue_date': c.get('issue_date'),
                'expiry_date': c.get('expiry_date'),
                'credential_id': c.get('credential_id'),
                'credential_url': c.get('credential_url'),
                'entity_type': 'certification', 'entity_id': c.get('id'),
                'profile_section': 'certifications'})

    langs = profile.get('languages') or []
    if langs:
        add_branch('sprog', 'Sprog', 'language')
        for l in langs:
            add_leaf('sprog', f"lang:{l.get('id')}", l.get('language', ''),
                     {'source': 'profil', 'kind': 'Sprog', 'level': l.get('proficiency'),
                      'entity_type': 'language', 'entity_id': l.get('id'),
                      'profile_section': 'languages'})

    goals = profile.get('learning_goals') or []
    gtext = (profile.get('goals') or '').strip()
    if goals or gtext:
        add_branch('maal', 'Mål', 'bullseye')
        if gtext:
            add_leaf('maal', 'goal:summary', gtext[:80], {'source': 'profil', 'kind': 'Karrieremål', 'detail': gtext})
        for g in goals:
            add_leaf('maal', f"goal:{g.get('id')}", g.get('title', ''), {
                'source': 'profil', 'kind': 'Mål', 'status': g.get('status'),
                'target_date': g.get('target_date'),
                'detail': g.get('description') or '',
                'entity_type': 'goal', 'entity_id': g.get('id'),
                'profile_section': 'goals'})

    links = profile.get('portfolio_links') or []
    if links:
        add_branch('portfolio', 'Portfolio & links', 'link')
        for link in links:
            add_leaf('portfolio', f"link:{link.get('id')}", link.get('label') or link.get('url') or 'Link', {
                'source': 'profil', 'kind': 'Portfolio-link', 'detail': link.get('url') or '',
                'url': link.get('url') or '', 'link_kind': link.get('kind') or 'link',
                'entity_type': 'link', 'entity_id': link.get('id'), 'profile_section': 'portfolio',
            })

    courses = profile.get('completed_courses') or []
    if courses:
        add_branch('kurser', 'Gennemførte kurser', 'award')
        for course in courses:
            key = course.get('handle') or course.get('title')
            add_leaf('kurser', stable_text_id('course', key), course.get('title') or 'Kursus', {
                'source': 'profil', 'kind': 'Gennemført kursus',
                'vendor': course.get('vendor') or '',
                'completed_date': course.get('completed_date') or '',
                'course_handle': course.get('handle') or '',
                'detail': course.get('certificate_note') or '',
                'entity_type': 'course', 'entity_id': course.get('title'), 'profile_section': 'courses',
            })

    paths = profile.get('learning_paths') or []
    if paths:
        add_branch('laeringsstier', 'Læringsstier', 'route')
        for path in paths:
            add_leaf('laeringsstier', f"path:{path.get('id')}", path.get('title') or 'Læringssti', {
                'source': path.get('source') or 'ai', 'kind': 'Læringssti',
                'detail': path.get('goal') or '',
                'status': path.get('status') or 'aktiv',
                'step_count': len(path.get('steps') or []),
                'entity_type': 'learning_path', 'entity_id': path.get('id'),
                'profile_section': 'learning-paths',
            })

    # Atomic memories branch, sub-labelled by their own category.
    if memories:
        add_branch('hukommelse', 'Hukommelse', 'brain')
        for m in memories:
            add_leaf('hukommelse', f"mem:{m.get('id')}", m.get('label', ''), {
                'source': m.get('source') or 'ai',
                'kind': _MEMORY_CATEGORY_LABELS.get(m.get('category'), 'Andet'),
                'category': m.get('category') or 'andet',
                'detail': m.get('detail'),
                'confidence': m.get('confidence'),
                'used_count': m.get('used_count'),
                'last_used_at': _iso(m.get('last_used_at')),
                'created_at': _iso(m.get('created_at')),
                'memory_id': m.get('id'),
            })

    if summary:
        add_branch('samtale', 'Samtale-resumé', 'comments')
        add_leaf('samtale', 'samtale:summary', summary[:80],
                 {'source': 'samtale', 'kind': 'Rullende resumé', 'detail': summary})

    return {
        'success': True,
        'nodes': nodes,
        'edges': edges,
        'completeness': completeness,
        'counts': {
            'memories': len(memories),
            'used_memories': sum(1 for m in memories if (m.get('used_count') or 0) > 0),
            'leaves': sum(1 for n in nodes if n['type'] == 'leaf'),
        },
    }


@api_bp.route('/api/profile/orders')
@login_required
def get_profile_orders_api():
    """Compact "my orders" feed for the profile page.

    Reuses the exact same strictly-user-scoped query and status mappings as the
    /min-tidslinje timeline so the profile card and the full page never disagree.
    Always degrades to an empty list so the profile page never breaks on a DB hiccup.
    """
    import datetime
    username = session.get('user')
    user_id = session.get('user_id')
    limit = request.args.get('limit', default=5, type=int) or 5
    limit = max(1, min(limit, 25))
    items = []
    try:
        import MySQLdb.cursors
        from db_compat import refresh_flask_mysql_connection
        import order_lifecycle
        from futurematch_ui import _ORDER_STATE, _ORDER_STATUS_LABELS, _ensure_timeline_tables
        mysql = getattr(current_app, 'mysql', None)
        refresh_flask_mysql_connection(mysql)
        conn = mysql.connection if mysql else None
        if conn is not None:
            _ensure_timeline_tables(conn)
            cur = conn.cursor(MySQLdb.cursors.DictCursor)
            cur.execute(
                """
                SELECT co.order_id, co.product_title, co.price, co.status,
                       co.created_at, co.completion_deadline, co.completion_status, co.variant_date,
                       oa.status AS approval_status
                FROM course_orders co
                LEFT JOIN order_approvals oa ON oa.order_id = co.order_id
                WHERE (co.username = %s OR (co.user_id IS NOT NULL AND co.user_id = %s))
                ORDER BY co.created_at DESC
                """,
                (username, user_id),
            )
            import order_fulfillment
            rows = cur.fetchall() or []
            cases = order_fulfillment.case_states(cur, rows[:limit])
            cur.close()
            now = datetime.datetime.now()
            for r in rows:
                raw_status = order_lifecycle.normalize_status(r.get('status') or 'pending')
                deadline = r.get('completion_deadline')
                state = _ORDER_STATE.get(raw_status, 'afventer')
                overdue = bool(
                    deadline and state not in ('gennemfoert', 'annulleret', 'afvist')
                    and deadline < now
                )
                price = r.get('price')
                items.append({
                    'order_id': r.get('order_id'),
                    'case': cases.get(r.get('order_id')),
                    'title': r.get('product_title') or 'Ukendt kursus',
                    'created_at': r.get('created_at').isoformat() if r.get('created_at') else None,
                    'status': raw_status,
                    'status_label': _ORDER_STATUS_LABELS.get(raw_status, raw_status),
                    'state': state,
                    # Same rule as /min-tidslinje: only while the order awaits approval.
                    'approval_label': (
                        order_lifecycle.approval_label(r.get('approval_status')) or None
                    ) if order_lifecycle.normalize_status(raw_status) == order_lifecycle.PENDING_APPROVAL else None,
                    'deadline': r.get('completion_deadline').isoformat() if r.get('completion_deadline') else None,
                    'overdue': overdue,
                    'price': float(price) if price is not None else None,
                })
    except Exception as e:
        current_app.logger.warning("Profile orders API: %s", e)
        return jsonify({'success': True, 'orders': [], 'total': 0, 'summary': {}})

    summary = {
        'total': len(items),
        'afventer': sum(1 for i in items if i['state'] in ('afventer', 'afventer_godkendelse')),
        'aktive': sum(1 for i in items if i['state'] in ('godkendt', 'booket')),
        'gennemfoert': sum(1 for i in items if i['state'] == 'gennemfoert'),
        'overdue': sum(1 for i in items if i['overdue']),
    }
    return jsonify({'success': True, 'orders': items[:limit], 'total': len(items), 'summary': summary})


# ── Company notification center (company_notifications, recipient-scoped) ──
#
# These power the fm notification center + bell badge. They read the
# company_notifications table (company_id + recipient scoped) — distinct from the
# legacy `notifications` table above, which other surfaces still use. All routes
# degrade to a safe empty/zero result so the shell never breaks.

@api_bp.route('/api/notifications/company')
@login_required
def company_notifications_list():
    """Recent notifications + unread count for the session user (unified table)."""
    try:
        import MySQLdb.cursors
        from notification_service import list_for_user, unread_count
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        rows = list_for_user(cur, session.get('user'), limit=20)
        unread = unread_count(cur, session.get('user'))
        cur.close()
        notifs = []
        for r in rows:
            created = r.get('created_at')
            notifs.append({
                'id': r.get('id'),
                'title': r.get('title'),
                'message': r.get('message'),
                'action_url': r.get('action_url'),
                'is_urgent': int(r.get('is_urgent') or 0),
                'is_read': int(r.get('is_read') or 0),
                'created_at': created.strftime('%d.%m %H:%M') if hasattr(created, 'strftime') else str(created or ''),
            })
        return jsonify({'notifications': notifs, 'unread_count': unread})
    except Exception as e:
        current_app.logger.warning("notifications list: %s", e)
        return jsonify({'notifications': [], 'unread_count': 0})


@api_bp.route('/api/notifications/company/unread_count')
@login_required
def company_notifications_unread_count():
    """Unread count for the bell badge poll — same source as the page (N-3.2)."""
    try:
        import MySQLdb.cursors
        from notification_service import unread_count
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        n = unread_count(cur, session.get('user'))
        cur.close()
        return jsonify({'unread_count': n})
    except Exception as e:
        current_app.logger.warning("notifications unread count: %s", e)
        return jsonify({'unread_count': 0})


@api_bp.route('/api/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
def company_notification_mark_read(notification_id):
    """Mark ONE of the caller's own notifications read (per-user read state)."""
    try:
        from notification_service import mark_read
        mysql = current_app.mysql
        cur = mysql.connection.cursor()
        mark_read(cur, session.get('user'), notification_id)
        mysql.connection.commit()
        cur.close()
        return jsonify({'success': True})
    except Exception as e:
        current_app.logger.error("notification mark read: %s", e)
        try:
            current_app.mysql.connection.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/notifications/mark_all_read', methods=['POST'])
@login_required
def notifications_mark_all_read():
    """Mark all of the caller's own notifications read."""
    try:
        from notification_service import mark_read
        mysql = current_app.mysql
        cur = mysql.connection.cursor()
        mark_read(cur, session.get('user'), None)
        mysql.connection.commit()
        cur.close()
        return jsonify({'success': True})
    except Exception as e:
        current_app.logger.error("notifications mark all: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@api_bp.route('/api/notifications/unread_list')
def unread_notifications_list():
    if 'user' not in session:
        return jsonify({'notifications': []})
    user_id = session.get('user')
    try:
        import MySQLdb.cursors
        cur = current_app.mysql.connection.cursor(MySQLdb.cursors.DictCursor)
        cur.execute("SELECT id, title, timestamp, image_url FROM notifications WHERE user_id = %s AND `read` = 0 ORDER BY timestamp DESC LIMIT 5", (user_id,))
        notifs = cur.fetchall()
        cur.close()
        return jsonify({'notifications': notifs})
    except Exception as e:
        current_app.logger.error("Error fetching unread notifications list: %s", e)
        return jsonify({'notifications': []})



