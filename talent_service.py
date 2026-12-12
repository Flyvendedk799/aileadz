"""Company-scoped talent workflows. Callers authorize, own the transaction, and commit.

Role versions and application snapshots are immutable. Exploring roles never writes an
interest signal. Development links extend user_learning_goals; paid actions remain in
the existing assignment review and order services.
"""
import datetime as dt
import json
import uuid
from competency import canonical_skill
from competency_model import identity, snapshot, evaluate

STAGES = {
    'submitted': ('screening', 'rejected'), 'screening': ('interview', 'rejected'),
    'interview': ('offer', 'rejected'), 'offer': ('accepted', 'rejected'),
    'accepted': (), 'rejected': (), 'withdrawn': (),
}
STAGE_LABELS = dict(submitted='Ansøgning modtaget', screening='Gennemgang', interview='Samtale',
                    offer='Tilbud', accepted='Accepteret', rejected='Afslag', withdrawn='Trukket tilbage')


def uid():
    return str(uuid.uuid4())


def dump(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def unpack(row):
    row = dict(row)
    for key in list(row):
        if key.endswith('_json'):
            row[key[:-5]] = json.loads(row[key] or '[]')
    return row


def date(value):
    try:
        return dt.date.fromisoformat(str(value))
    except (ValueError, TypeError):
        raise ValueError('Vælg en gyldig dato.') from None


def requirements(value):
    """UI lines: competency | expected level | optional required people."""
    result = []
    lines = value.splitlines() if isinstance(value, str) else value
    if not isinstance(lines, list) or not 1 <= len(lines) <= 100:
        raise ValueError('Angiv 1–100 kompetencekrav.')
    for line in lines:
        if isinstance(line, str):
            parts = line.split('|')
            item = dict(skill=parts[0], target_level=parts[1] if len(parts) > 1 else None,
                        required_people=parts[2] if len(parts) > 2 else 1)
        else:
            item = line
        try:
            name = canonical_skill(item['skill'])
            level, count = int(item['target_level']), int(item.get('required_people', 1))
            if not name or not 1 <= level <= 5 or not 1 <= count <= 100000:
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ValueError('Hvert krav skal have et navn, niveau 1–5 og et positivt antal medarbejdere.') from None
        result.append(dict(skill=name, competency_id=identity(name), target_level=level, required_people=count))
    if len({r['competency_id'] for r in result}) != len(result):
        raise ValueError('Samme kompetence må kun stå én gang.')
    return result


def member(cur, company_id, user_id):
    cur.execute("SELECT u.id, u.username, cu.department, cu.job_title FROM users u JOIN company_users cu ON cu.user_id=u.id "
                "WHERE cu.company_id=%s AND u.id=%s AND cu.status='active'", (company_id, user_id))
    row = cur.fetchone()
    if not row:
        raise ValueError('Medarbejderen er ikke aktiv i virksomheden.')
    return row


def flags(cur, company_id):
    cur.execute('SELECT * FROM talent_settings WHERE company_id=%s', (company_id,))
    return cur.fetchone() or dict(roles_enabled=False, mobility_enabled=False, planning_enabled=False)


def set_flags(cur, company_id, data):
    values = [int(bool(data.get(k))) for k in ('roles_enabled', 'mobility_enabled', 'planning_enabled')]
    if (values[1] or values[2]) and not values[0]:
        raise ValueError('Aktivér roller før muligheder og planlægning.')
    cur.execute('INSERT INTO talent_settings (company_id,roles_enabled,mobility_enabled,planning_enabled) VALUES (%s,%s,%s,%s) '
                'ON DUPLICATE KEY UPDATE roles_enabled=VALUES(roles_enabled),mobility_enabled=VALUES(mobility_enabled),planning_enabled=VALUES(planning_enabled)',
                (company_id, *values))


def roles(cur, company_id, published=True):
    cur.execute('SELECT * FROM talent_role_versions WHERE company_id=%s' + (' AND published=1' if published else '') + ' ORDER BY title,version DESC', (company_id,))
    return [unpack(r) for r in cur.fetchall()]


def latest_roles(cur, company_id, published=True):
    """One row per role: its highest version (among the published ones by default).

    Publishing a new version leaves the old one published, and a role can be
    retitled between versions, so "newest" is the version number, never row order."""
    newest = {}
    for r in roles(cur, company_id, published=published):
        if r['role_id'] not in newest or int(r['version']) > int(newest[r['role_id']]['version']):
            newest[r['role_id']] = r
    return sorted(newest.values(), key=lambda r: (r.get('title') or '').casefold())


def role(cur, company_id, version_id, *, published=True):
    cur.execute('SELECT * FROM talent_role_versions WHERE company_id=%s AND id=%s' + (' AND published=1' if published else ''), (company_id, version_id))
    row = cur.fetchone()
    if not row:
        raise ValueError('Rollen findes ikke eller er ikke offentliggjort.')
    return unpack(row)


def save_role(cur, company_id, title, reqs, role_id=None):
    if not title.strip():
        raise ValueError('Angiv en rolletitel.')
    version = 1
    if role_id:
        cur.execute('SELECT version FROM talent_role_versions WHERE company_id=%s AND role_id=%s ORDER BY version DESC FOR UPDATE', (company_id, role_id))
        previous = cur.fetchall()
        if not previous:
            raise ValueError('Rollen findes ikke.')
        version = int(previous[0]['version']) + 1
    rid, vid = role_id or uid(), uid()
    cur.execute('INSERT INTO talent_role_versions (id,company_id,role_id,version,title,requirements_json) VALUES (%s,%s,%s,%s,%s,%s)',
                (vid, company_id, rid, version, title.strip()[:255], dump(requirements(reqs))))
    return vid


def assign_role(cur, company_id, user_id, version_id):
    member(cur, company_id, user_id)
    role(cur, company_id, version_id)
    cur.execute('INSERT INTO talent_role_assignments (company_id,user_id,role_version_id) VALUES (%s,%s,%s) '
                'ON DUPLICATE KEY UPDATE role_version_id=VALUES(role_version_id),updated_at=CURRENT_TIMESTAMP', (company_id, user_id, version_id))


def _name(cur, company_id, user_id):
    from person_names import display_name
    return display_name(cur, company_id, user_id=user_id, default='En kollega')


def _tell(cur, company_id, user_id, title, message, url, *, actor=None, key=None):
    """One in-app card to one person, inside the caller's transaction."""
    from notification_service import notify_user
    notify_user(cur, title=title, message=message, user_id=user_id, company_id=company_id,
                action_url=url, actor_user_id=actor, dedupe_key=key)


def _tell_hiring_team(cur, company_id, oid, title, message, *, actor=None, key=None):
    cur.execute('SELECT user_id FROM talent_hiring_members WHERE company_id=%s AND opportunity_id=%s', (company_id, oid))
    for row in cur.fetchall():
        _tell(cur, company_id, row['user_id'], title, message, '/muligheder/ansaettelsesteam', actor=actor,
              key=key and '%s:%s' % (key, row['user_id']))


def employee_state(cur, company_id, user_id, profile=None):
    who = member(cur, company_id, user_id)
    if profile is None:
        from app1.user_profile_db import get_full_profile
        profile = get_full_profile(who['username'])
    cur.execute('SELECT skill_name,current_level,target_level,updated_at FROM employee_skills_matrix WHERE company_id=%s AND employee_id=%s', (company_id, user_id))
    matrix = list(cur.fetchall())
    state = snapshot(profile, matrix)
    cur.execute('SELECT role_version_id FROM talent_role_assignments WHERE company_id=%s AND user_id=%s', (company_id, user_id))
    assignment = cur.fetchone()
    state['current_role'] = role(cur, company_id, assignment['role_version_id']) if assignment else None
    state['readiness'] = evaluate(state, state['current_role']['requirements'], version=state['current_role']['id']) if state['current_role'] else None
    return state


def assess(cur, company_id, user_id, skill, level, kind, actor_id, source_ref, note=''):
    who = member(cur, company_id, user_id)
    name = canonical_skill(skill)
    if not name or kind not in ('self', 'manager') or not 1 <= int(level) <= 5 or not source_ref:
        raise ValueError('Angiv kompetence og niveau 1–5.')
    if kind == 'self' and user_id != actor_id:
        raise ValueError('Du kan kun selvvurdere dine egne kompetencer.')
    cur.execute('SELECT id FROM talent_assessments WHERE company_id=%s AND user_id=%s AND competency_id=%s AND kind=%s AND source_ref=%s',
                (company_id, user_id, identity(name), kind, source_ref))
    if cur.fetchone():
        return
    cur.execute('INSERT INTO talent_assessments (id,company_id,user_id,competency_id,skill_name,level,kind,actor_user_id,source_ref,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (uid(), company_id, user_id, identity(name), name, int(level), kind, actor_id, source_ref[:100], note[:4000]))
    if kind == 'manager':
        from skill_history import record_snapshot
        from skill_history import set_matrix_level
        previous = set_matrix_level(cur, company_id, user_id, name, level)
        if not record_snapshot(cur, company_id, user_id, name, level, previous_level=previous, source='manager_review'):
            if previous != int(level):
                raise ValueError('Historikken kunne ikke gemmes. Prøv igen.')
    else:
        from competency import score_to_level, skill_category
        cur.execute('INSERT INTO user_skills (username,skill_name,skill_level,numeric_level,category,source) VALUES (%s,%s,%s,%s,%s,%s) '
                    'ON DUPLICATE KEY UPDATE skill_level=VALUES(skill_level),numeric_level=VALUES(numeric_level),source=VALUES(source)',
                    (who['username'], name, score_to_level(level), int(level), skill_category(name), 'manual'))
    if kind == 'manager':
        _tell(cur, company_id, user_id, 'Ny vurdering fra din leder',
              '%s har vurderet %s til niveau %s af 5.' % (_name(cur, company_id, actor_id), name, int(level)),
              '/udvikling', actor=actor_id, key='talent-assessment:%s' % source_ref[:100])


def link_goal(cur, company_id, user_id, goal_id, reqs, review_date, actions, shared):
    who = member(cur, company_id, user_id)
    cur.execute('SELECT id FROM user_learning_goals WHERE id=%s AND username=%s', (goal_id, who['username']))
    if not cur.fetchone():
        raise ValueError('Vælg et af dine eksisterende udviklingsmål.')
    reqs = requirements(reqs)
    baseline = evaluate(employee_state(cur, company_id, user_id), reqs)
    clean = []
    for action in actions:
        if action.get('kind') not in ('practice', 'mentoring', 'course', 'assessment') or not action.get('title', '').strip():
            raise ValueError('Vælg en handling og beskriv næste skridt.')
        linked_order = action.get('order_id') or None
        if linked_order:
            cur.execute('SELECT order_id FROM course_orders WHERE company_id=%s AND user_id=%s AND order_id=%s', (company_id, user_id, linked_order))
            if not cur.fetchone() or action['kind'] != 'course':
                raise ValueError('Vælg en af dine egne kursusbestillinger.')
        clean.append(dict(id=uid(), kind=action['kind'], title=action['title'][:500], done=False, order_id=linked_order))
    # The link follows the goal's own visibility (goal_service): a goal that is
    # already shared with HR brings its new link along, and sharing here shares the goal.
    import goal_service
    shared = bool(shared) or goal_service.own_goal_is_shared(cur, company_id, who['username'], goal_id)
    link_id = uid()
    cur.execute('INSERT INTO talent_goal_links (id,company_id,user_id,goal_id,shared,requirements_json,baseline_json,actions_json,review_date) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (link_id, company_id, user_id, goal_id, int(shared), dump(reqs), dump(baseline), dump(clean), date(review_date)))
    if shared:
        goal_service.share_own_goal(cur, company_id, user_id, goal_id, True)
    return link_id


def share_goal(cur, company_id, user_id, link_id, shared):
    """The owner shares or unshares a development goal with HR, from the talent workspace.

    Visibility belongs to the goal (goal_service), so every link of that goal moves with it."""
    import goal_service
    cur.execute('SELECT goal_id FROM talent_goal_links WHERE company_id=%s AND user_id=%s AND id=%s', (company_id, user_id, link_id))
    row = cur.fetchone()
    if not row or goal_service.share_own_goal(cur, company_id, user_id, row['goal_id'], shared) is None:
        raise ValueError('Udviklingsmålet findes ikke.')


def _mark_course_steps(cur, company_id, links):
    """A course step follows its order: done exactly when that order is completed."""
    wanted = sorted({s['order_id'] for l in links for s in l['actions'] if s.get('order_id')})
    if not wanted:
        return
    cur.execute('SELECT order_id,status FROM course_orders WHERE company_id=%%s AND order_id IN (%s)' % ','.join(['%s'] * len(wanted)),
                [company_id] + wanted)
    status = {r['order_id']: r['status'] for r in cur.fetchall()}
    for l in links:
        for s in l['actions']:
            if s.get('order_id') in status:
                s['done'] = status[s['order_id']] == 'completed'


def _same_owner(row):
    """The goal row belongs to the linked user. Compared here, not in SQL: ``users``
    and ``user_learning_goals`` can carry different utf8mb4 collations (a table created
    with ``DEFAULT CHARSET=utf8mb4`` gets the charset default, ``users`` the server's),
    and MySQL refuses ``=`` across two implicit collations (error 1267)."""
    return (row.pop('goal_username', None) or '').casefold() == (row.pop('link_username', None) or '').casefold()


def complete_course_steps(cur, company_id, user_id, order_id):
    """Persist "done" on every development-goal step linked to a completed order.

    Returns the titles of the goals that moved, so the caller can tell the learner."""
    cur.execute('SELECT l.id,l.actions_json,g.title,g.username AS goal_username,u.username AS link_username '
                'FROM talent_goal_links l JOIN users u ON u.id=l.user_id '
                'JOIN user_learning_goals g ON g.id=l.goal_id '
                'WHERE l.company_id=%s AND l.user_id=%s', (company_id, user_id))
    moved = []
    for row in [r for r in cur.fetchall() if _same_owner(r)]:
        actions = json.loads(row['actions_json'] or '[]')
        hit = [a for a in actions if a.get('order_id') == order_id and not a.get('done')]
        if not hit:
            continue
        for a in hit:
            a['done'] = True
        cur.execute('UPDATE talent_goal_links SET actions_json=%s WHERE company_id=%s AND user_id=%s AND id=%s',
                    (dump(actions), company_id, user_id, row['id']))
        moved.append(row['title'])
    return moved


def learner_goal_orders(cur, company_id, user_id):
    """Live course evidence for personal goals. Recheck ownership after substitutions."""
    links = goals(cur, company_id, user_id)
    pairs = {(link["goal_id"], action["order_id"]) for link in links for action in link["actions"]
             if action.get("kind") == "course" and action.get("order_id")}
    if not pairs:
        return {}
    ids = sorted({order_id for _, order_id in pairs})
    cur.execute("SELECT order_id, product_title, status FROM course_orders WHERE company_id=%s AND user_id=%s "
                "AND order_id IN (" + ",".join(["%s"] * len(ids)) + ") ORDER BY created_at DESC",
                [company_id, user_id] + ids)
    result = {}
    for row in cur.fetchall() or []:
        for goal_id, order_id in pairs:
            if row["order_id"] == order_id:
                result.setdefault(goal_id, []).append(row)
    return result


def goals(cur, company_id, user_id=None, *, hr=False):
    clause = ' AND l.shared=1' if hr else ' AND l.user_id=%s'
    cur.execute('SELECT l.*,g.title,g.status,g.username AS goal_username,u.username AS link_username '
                'FROM talent_goal_links l JOIN users u ON u.id=l.user_id '
                'JOIN user_learning_goals g ON g.id=l.goal_id '
                'JOIN company_users cu ON cu.user_id=l.user_id AND cu.company_id=l.company_id '
                "WHERE l.company_id=%s AND cu.status='active'" + clause + ' ORDER BY l.review_date',
                (company_id,) if hr else (company_id, user_id))
    links = [unpack(r) for r in cur.fetchall() if _same_owner(r)]
    _mark_course_steps(cur, company_id, links)
    return links


def save_opportunity(cur, company_id, actor_id, data, *, external_owner=False):
    role(cur, company_id, data['role_version_id'])
    if data['kind'] not in ('role', 'project') or not data['title'].strip() or date(data['deadline']) < dt.date.today():
        raise ValueError('Angiv titel, type og en fremtidig frist.')
    team = sorted(set([actor_id] + [int(i) for i in data.get('team', [])]))
    for person in team:
        # Only the authenticated acting platform administrator may be external.
        # Every explicitly added colleague still needs active company membership.
        if person != actor_id or not external_owner:
            member(cur, company_id, person)
    oid = uid()
    cur.execute('INSERT INTO talent_opportunities (id,company_id,role_version_id,kind,title,description,department,location,deadline,owner_user_id,hiring_team_json) '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (oid, company_id, data['role_version_id'], data['kind'], data['title'][:255], data.get('description','')[:8000],
                 data.get('department','')[:100], data.get('location','')[:150], date(data['deadline']), actor_id, '[]'))
    for person in team:
        cur.execute('INSERT INTO talent_hiring_members (company_id,user_id,opportunity_id) VALUES (%s,%s,%s)', (company_id, person, oid))
    return oid


def opportunity(cur, company_id, oid, lock=False):
    cur.execute('SELECT * FROM talent_opportunities WHERE company_id=%s AND id=%s' + (' FOR UPDATE' if lock else ''), (company_id, oid))
    row = cur.fetchone()
    if not row:
        raise ValueError('Muligheden findes ikke.')
    return unpack(row)


def hiring_access(cur, company_id, user_id, oid):
    cur.execute('SELECT user_id FROM talent_hiring_members WHERE company_id=%s AND user_id=%s AND opportunity_id=%s', (company_id, user_id, oid))
    return bool(cur.fetchone())


def application_snapshot(profile, state, sections):
    allowed = ('headline', 'bio', 'experience', 'education', 'certifications', 'completed_courses', 'languages', 'portfolio_links')
    result = {'name': profile.get('username') or ''}
    result.update({k: profile.get(k) for k in allowed if k in sections})
    if 'skills' in sections:
        result['skills'] = [{k: r[k] for k in ('name', 'level', 'provisional', 'disagreement')} for r in state['skills']]
    return result


def apply(cur, company_id, user_id, oid, snapshot_data):
    member(cur, company_id, user_id)
    opp = opportunity(cur, company_id, oid, lock=True)
    if opp['status'] != 'published' or date(opp['deadline']) < dt.date.today():
        raise ValueError('Muligheden modtager ikke længere ansøgninger.')
    cur.execute('INSERT INTO talent_applications (id,company_id,user_id,opportunity_id,snapshot_json,history_json) VALUES (%s,%s,%s,%s,%s,%s)',
                (uid(), company_id, user_id, oid, dump(snapshot_data), dump([dict(stage='submitted', at=str(dt.datetime.now(dt.timezone.utc)))])))
    _tell_hiring_team(cur, company_id, oid, 'Ny ansøgning',
                      '%s har søgt "%s".' % (_name(cur, company_id, user_id), opp['title']),
                      actor=user_id, key='talent-application:%s:%s' % (oid, user_id))


def transition(cur, company_id, user_id, application_id, target, revision):
    cur.execute('SELECT * FROM talent_applications WHERE company_id=%s AND id=%s FOR UPDATE', (company_id, application_id))
    app = cur.fetchone()
    if not app or int(app['revision']) != int(revision):
        raise ValueError('Ansøgningen er ændret. Genindlæs siden.')
    own = app['user_id'] == user_id
    opp = opportunity(cur, company_id, app['opportunity_id'])
    allowed = list(STAGES.get(app['status'], ()))
    if app['status'] == 'screening' and opp['kind'] == 'project':
        allowed.append('offer')
    if target == 'withdrawn':
        permitted = own and app['status'] not in ('accepted', 'rejected', 'withdrawn')
    elif target == 'accepted':
        permitted = own and app['status'] == 'offer'
    else:
        permitted = target in allowed and target != 'accepted' and hiring_access(cur, company_id, user_id, opp['id'])
    if not permitted:
        raise ValueError('Denne ændring er ikke tilladt.')
    history = json.loads(app['history_json'])
    history.append(dict(stage=target, at=str(dt.datetime.now(dt.timezone.utc)), actor='applicant' if own else 'hiring_team'))
    cur.execute('UPDATE talent_applications SET status=%s,revision=revision+1,history_json=%s,updated_at=CURRENT_TIMESTAMP WHERE company_id=%s AND id=%s',
                (target, dump(history), company_id, application_id))
    label = STAGE_LABELS.get(target, target)
    key = 'talent-stage:%s:%s' % (application_id, target)
    if own:
        _tell_hiring_team(cur, company_id, opp['id'], 'Ansøgning opdateret',
                          '%s: %s til "%s".' % (label, _name(cur, company_id, user_id), opp['title']), actor=user_id, key=key)
    else:
        _tell(cur, company_id, app['user_id'], 'Nyt om din ansøgning',
              'Din ansøgning til "%s" har nu status: %s.' % (opp['title'], label), '/udvikling', actor=user_id, key=key)


def confirm_placement(cur, company_id, application_id):
    cur.execute("SELECT * FROM talent_applications WHERE company_id=%s AND id=%s AND status='accepted' FOR UPDATE", (company_id, application_id))
    app = cur.fetchone()
    if not app or app['placement_confirmed']:
        raise ValueError('Placeringen er ikke klar eller allerede bekræftet.')
    member(cur, company_id, app['user_id'])
    opp = opportunity(cur, company_id, app['opportunity_id'])
    if opp['kind'] == 'role':
        assign_role(cur, company_id, app['user_id'], opp['role_version_id'])
        # The person's title (and department, when the role names one) follows the
        # confirmed move, so the profile, the CV and the employee list agree with it.
        title = role(cur, company_id, opp['role_version_id'])['title']
        cur.execute('UPDATE company_users SET job_title=%s WHERE company_id=%s AND user_id=%s', (title[:150], company_id, app['user_id']))
        if (opp.get('department') or '').strip():
            cur.execute('UPDATE company_users SET department=%s WHERE company_id=%s AND user_id=%s',
                        (opp['department'].strip()[:100], company_id, app['user_id']))
    else:
        cur.execute('INSERT INTO talent_project_members (company_id,user_id,opportunity_id) VALUES (%s,%s,%s)', (company_id, app['user_id'], opp['id']))
    cur.execute('UPDATE talent_applications SET placement_confirmed=1 WHERE company_id=%s AND id=%s', (company_id, application_id))
    _tell(cur, company_id, app['user_id'], 'Din placering er bekræftet',
          'HR har bekræftet din plads i "%s".' % opp['title'], '/udvikling', key='talent-placement:%s' % application_id)
    # For the caller to emit AFTER it has committed (event_bus commits its own row).
    who = member(cur, company_id, app['user_id'])
    return dict(user_id=app['user_id'], username=who['username'], kind=opp['kind'], opportunity=opp['title'],
                job_title=who.get('job_title'), department=who.get('department'))


def coverage(states, reqs, k):
    """Each cell is suppressed unless both it and its complement meet the privacy floor."""
    result = []
    for req in reqs:
        buckets = dict(assessed=0, provisional=0, unknown=0, below=0)
        for state in states:
            row = evaluate(state, [req])['requirements'][0]
            key = 'unknown' if row['status'] == 'unknown' else 'below' if row['status'] == 'below_target' else 'provisional' if row['provisional'] else 'assessed'
            buckets[key] += 1
        suppressed = len(states) < k or any(0 < n < k for n in buckets.values())
        result.append({**req, 'counts': None if suppressed else buckets, 'suppressed': suppressed,
                       'remaining': None if suppressed else max(0, req['required_people'] - buckets['assessed'])})
    return result


def scenario_coverage(cur, company_id, people, department, reqs, k):
    """Coverage of a scenario's requirements over the active people in its scope
    (all of ``people`` when ``department`` is empty). ``None`` above the bounded pilot
    workload: a partial cohort is never presented as the whole workforce."""
    in_scope = [p for p in people if not department or p.get('department') == department]
    if len(in_scope) > 500:
        return None
    return coverage(cohort_states(cur, company_id, in_scope), reqs, k)


def save_scenario(cur, company_id, data):
    reqs = requirements(data['requirements'])
    if not data['title'].strip() or date(data['target_date']) < dt.date.today():
        raise ValueError('Angiv titel og en fremtidig måldato.')
    sid = uid()
    cur.execute('INSERT INTO talent_scenarios (id,company_id,title,department,target_date,requirements_json,actions_json) VALUES (%s,%s,%s,%s,%s,%s,%s)',
                (sid, company_id, data['title'][:255], data.get('department','')[:100], date(data['target_date']), dump(reqs), dump(data.get('actions', []))))
    return sid


def publish_scenario(cur, company_id, scenario_id):
    cur.execute('SELECT * FROM talent_scenarios WHERE company_id=%s AND id=%s FOR UPDATE', (company_id, scenario_id))
    row = cur.fetchone()
    if not row or row['status'] != 'draft':
        raise ValueError('Scenariet findes ikke som kladde.')
    for req in json.loads(row['requirements_json']):
        cur.execute('SELECT id FROM company_skill_targets WHERE company_id=%s AND COALESCE(department,\'\')=%s AND skill_name=%s FOR UPDATE',
                    (company_id, row['department'] or '', req['skill']))
        target = cur.fetchone()
        if target:
            cur.execute('UPDATE company_skill_targets SET target_level=%s WHERE company_id=%s AND id=%s', (req['target_level'], company_id, target['id']))
        else:
            cur.execute('INSERT INTO company_skill_targets (company_id,department,skill_name,target_level,priority) VALUES (%s,%s,%s,%s,%s)',
                        (company_id, row['department'] or '', req['skill'], req['target_level'], 'medium'))
    cur.execute("UPDATE talent_scenarios SET status='published' WHERE company_id=%s AND id=%s", (company_id, scenario_id))


def cohort_states(cur, company_id, people):
    """Batch planning reads: no biographies, ambitions or private goal data are loaded."""
    ids = {p['id'] for p in people}
    profiles = {user_id: {'skills': []} for user_id in ids}
    matrix = {user_id: [] for user_id in ids}
    cur.execute("SELECT u.id,us.skill_name,us.skill_level,us.numeric_level,us.source FROM user_skills us "
                "JOIN users u ON u.username=us.username JOIN company_users cu ON cu.user_id=u.id "
                "WHERE cu.company_id=%s AND cu.status='active'", (company_id,))
    for row in cur.fetchall():
        if row['id'] in ids:
            profiles[row['id']]['skills'].append(row)
    cur.execute("SELECT esm.employee_id,esm.skill_name,esm.current_level,esm.updated_at FROM employee_skills_matrix esm "
                "JOIN company_users cu ON cu.user_id=esm.employee_id AND cu.company_id=esm.company_id "
                "WHERE esm.company_id=%s AND cu.status='active'", (company_id,))
    for row in cur.fetchall():
        if row['employee_id'] in ids:
            matrix[row['employee_id']].append(row)
    return [snapshot(profiles[user_id], matrix[user_id]) for user_id in ids]


def _readiness_brief(r):  # also used by hr_tools for one employee
    """Readiness without internals: what is covered, what is missing, what is unknown."""
    if not r:
        return None
    if not r.get('available'):
        return dict(available=False)
    return dict(available=True, covered=r['counts']['satisfied'], total=r['total'], self_assessed_only=r['counts']['provisional'],
                requirements=[dict(skill=i['skill'], level=i['current_level'], target=i['target_level'], status=i['status'],
                                   self_assessed=bool(i['provisional'])) for i in r['requirements']])


def overview(cur, company_id, user_id, explore_role=None):
    """One person's own development picture for the assistant: role readiness,
    development goals with their steps, and (when the company uses internal
    mobility) open opportunities and the person's applications.

    Read-only and private to the person: exploring a role stores nothing."""
    state = employee_state(cur, company_id, user_id)
    settings = flags(cur, company_id)
    out = dict(workspace_url='/udvikling', current_role=None, goals=[], roles=[], explored_role=None,
               opportunities=[], applications=[])
    if state.get('current_role'):
        out['current_role'] = dict(title=state['current_role']['title'], readiness=_readiness_brief(state['readiness']))
    for link in goals(cur, company_id, user_id):
        out['goals'].append(dict(goal_id=link['goal_id'], title=link['title'], shared_with_hr=bool(link['shared']),
                                 review_date=str(link['review_date']) if link.get('review_date') else None,
                                 readiness=_readiness_brief(evaluate(state, link['requirements'])),
                                 steps=[dict(title=s['title'], kind=s['kind'], done=bool(s.get('done'))) for s in link['actions']]))
    if settings.get('roles_enabled'):
        published = roles(cur, company_id)
        out['roles'] = sorted({r['title'] for r in published})[:25]
        wanted = (explore_role or '').strip().casefold()
        if wanted:
            match = next((r for r in published if r['title'].casefold() == wanted), None) \
                or next((r for r in published if wanted in r['title'].casefold()), None)
            if match:
                out['explored_role'] = dict(title=match['title'], readiness=_readiness_brief(
                    evaluate(state, match['requirements'], version=match['id'])))
    if settings.get('mobility_enabled'):
        cur.execute("SELECT id,title,kind,department,location,deadline FROM talent_opportunities "
                    "WHERE company_id=%s AND status='published' AND deadline>=CURRENT_DATE ORDER BY deadline,title", (company_id,))
        out['opportunities'] = [dict(title=o['title'], kind=o['kind'], department=o.get('department') or '',
                                     location=o.get('location') or '', deadline=str(o['deadline']), url='/muligheder')
                                for o in cur.fetchall()][:15]
        cur.execute('SELECT a.status,o.title FROM talent_applications a JOIN talent_opportunities o ON o.id=a.opportunity_id '
                    'AND o.company_id=a.company_id WHERE a.company_id=%s AND a.user_id=%s ORDER BY a.created_at DESC', (company_id, user_id))
        out['applications'] = [dict(title=a['title'], stage=STAGE_LABELS.get(a['status'], a['status'])) for a in cur.fetchall()]
    return out
