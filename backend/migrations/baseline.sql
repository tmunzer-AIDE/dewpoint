-- SPDX-License-Identifier: Apache-2.0
-- Dewpoint's database, whole: every table, function, policy and grant, as `pg_dump --schema-only --no-owner` wrote
-- them, then the rows a new database starts with. Revision 0001 creates the group roles, then runs this file in one
-- transaction. A schema change edits this file; there is no second revision before the first release.

-- A function may name a table created further down.
SET LOCAL check_function_bodies = false;

--
-- Name: pgcrypto; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA public;

--
-- Name: EXTENSION pgcrypto; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION pgcrypto IS 'cryptographic functions';

--
-- Name: app_tenant_id(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.app_tenant_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid $$;

--
-- Name: app_user_id(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.app_user_id() RETURNS uuid
    LANGUAGE sql STABLE
    AS $$ SELECT NULLIF(current_setting('app.user_id', true), '')::uuid $$;

--
-- Name: audit_append(uuid, uuid, text, text, text, jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
  v_scope text := COALESCE(p_tenant::text, 'platform');
  v_prev bytea;
  v_seq bigint;
  v_ts timestamptz := date_trunc('microseconds', clock_timestamp());
  v_tt text := COALESCE(p_target_type, '');
  v_tid text := COALESCE(p_target_id, '');
  v_details jsonb := COALESCE(p_details, '{}'::jsonb);
BEGIN
  IF p_tenant IS NOT NULL AND p_tenant IS DISTINCT FROM app_tenant_id() THEN
    RAISE EXCEPTION 'audit tenant mismatch';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('audit:' || v_scope, 0));
  SELECT hash INTO v_prev FROM audit_log WHERE scope = v_scope ORDER BY seq DESC LIMIT 1;
  IF v_prev IS NULL THEN  -- a scope pruned whole goes on from its checkpoint, the last entry pruned
    SELECT hash INTO v_prev FROM audit_checkpoints WHERE scope = v_scope ORDER BY seq DESC LIMIT 1;
  END IF;
  v_prev := COALESCE(v_prev, decode(repeat('00', 32), 'hex'));
  v_seq := nextval(pg_get_serial_sequence('audit_log', 'seq'));
  INSERT INTO audit_log(seq, scope, tenant_id, actor_id, action, target_type, target_id, details, created_at,
                        prev_hash, hash)
  VALUES (v_seq, v_scope, p_tenant, p_actor, p_action, v_tt, v_tid, v_details, v_ts, v_prev,
          sha256(v_prev || convert_to(audit_canonical(v_seq, v_scope, p_actor, p_action, v_tt, v_tid, v_details, v_ts), 'UTF8')));
  RETURN v_seq;
END $$;

--
-- Name: audit_canonical(bigint, text, uuid, text, text, text, jsonb, timestamp with time zone); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) RETURNS text
    LANGUAGE sql IMMUTABLE
    AS $$
  SELECT concat_ws('|', p_seq, p_scope, COALESCE(p_actor::text, ''), p_action, p_tt, p_tid, p_details::text,
                   to_char(p_ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
$$;

--
-- Name: audit_prune(text, bigint, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_prune(p_scope text, p_through bigint, p_older_than_days integer) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
  v_count bigint;
BEGIN
  IF NOT audit_pruning_enabled() THEN
    RAISE EXCEPTION 'audit pruning is disabled outside a development deployment until an off-host anchor sink (#3)';
  END IF;
  IF p_older_than_days < 30 THEN
    RAISE EXCEPTION 'an audit retention under 30 days';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM audit_checkpoints c JOIN audit_log l ON l.scope = c.scope AND l.seq = c.seq
                 AND l.hash = c.hash WHERE c.scope = p_scope AND c.seq = p_through) THEN
    RAISE EXCEPTION 'no recorded checkpoint matches that entry';
  END IF;
  IF (SELECT created_at FROM audit_log WHERE scope = p_scope AND seq = p_through)
     >= statement_timestamp() - make_interval(days => p_older_than_days) THEN
    RAISE EXCEPTION 'that entry is within the audit retention';
  END IF;
  PERFORM pg_advisory_xact_lock(hashtextextended('audit:' || p_scope, 0));  -- appends to the scope wait
  PERFORM set_config('dewpoint.audit_pruning', 'on', true);
  DELETE FROM audit_log WHERE scope = p_scope AND seq <= p_through;
  GET DIAGNOSTICS v_count = ROW_COUNT;
  PERFORM set_config('dewpoint.audit_pruning', 'off', true);
  RETURN v_count;
END $$;

--
-- Name: audit_pruning_enabled(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_pruning_enabled() RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT COALESCE((SELECT environment = 'development' FROM platform_settings WHERE id = 1), false)
$$;

--
-- Name: audit_reject(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.audit_reject() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  -- audit_prune() alone deletes, as the owner, with its flag set for its own statement: no other role may delete
  IF TG_OP = 'DELETE' AND current_setting('dewpoint.audit_pruning', true) = 'on' THEN RETURN OLD; END IF;
  RAISE EXCEPTION 'audit_log is append-only';
END $$;

--
-- Name: cancel_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.cancel_candidates(max_rows integer) RETURNS TABLE(tenant_id uuid, request_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT r.tenant_id, r.id FROM run_requests r JOIN runs u ON u.id = r.id
  WHERE r.status = 'started' AND r.cancel_requested_at IS NOT NULL AND r.cancel_sent_at IS NULL
    AND u.status = 'running'
    AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = r.tenant_id AND f.item_id = r.id AND f.kind = 'cancel' AND (f.held_at IS NOT NULL OR f.due_at > now()))
  ORDER BY r.cancel_tried_at NULLS FIRST, r.cancel_requested_at, r.id
  LIMIT max_rows
$$;

--
-- Name: disable_production_runs(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.disable_production_runs() RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE was boolean;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtextextended('dewpoint:production-gate', 0));
  SELECT production_runs INTO was FROM platform_settings WHERE id = 1 FOR UPDATE;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'the deployment''s environment is not recorded';
  END IF;
  UPDATE platform_settings SET production_runs = false WHERE id = 1;
  RETURN was;
END $$;

--
-- Name: dispatch_candidates(integer, timestamp with time zone, uuid); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.dispatch_candidates(max_tenants integer, after_queued_at timestamp with time zone, after_request uuid) RETURNS TABLE(tenant_id uuid, request_id uuid, queued_at timestamp with time zone)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT due.tenant_id, due.request_id, due.queued_at FROM (
    SELECT DISTINCT ON (r.tenant_id) r.tenant_id, r.id AS request_id, r.queued_at
    FROM run_requests r
    WHERE r.status = 'queued' AND r.next_attempt_at <= now()
      AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = r.tenant_id AND f.item_id = r.id AND f.kind = 'dispatch' AND (f.held_at IS NOT NULL OR f.due_at > now()))
    ORDER BY r.tenant_id, r.queued_at, r.id
  ) due
  WHERE after_queued_at IS NULL OR (due.queued_at, due.request_id) > (after_queued_at, after_request)
  ORDER BY due.queued_at, due.request_id
  LIMIT max_tenants
$$;

--
-- Name: dispatch_next(uuid[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.dispatch_next(tenants uuid[]) RETURNS TABLE(tenant_id uuid, request_id uuid, queued_at timestamp with time zone)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT due.tenant_id, due.request_id, due.queued_at FROM (
    SELECT DISTINCT ON (r.tenant_id) r.tenant_id, r.id AS request_id, r.queued_at
    FROM run_requests r
    WHERE r.tenant_id = ANY(tenants) AND r.status = 'queued' AND r.next_attempt_at <= now()
      AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = r.tenant_id AND f.item_id = r.id AND f.kind = 'dispatch' AND (f.held_at IS NOT NULL OR f.due_at > now()))
    ORDER BY r.tenant_id, r.queued_at, r.id
  ) due
  ORDER BY due.queued_at, due.request_id
$$;

--
-- Name: draft_snapshots_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.draft_snapshots_immutable() RETURNS trigger
    LANGUAGE plpgsql
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  RAISE EXCEPTION 'draft_snapshots rows are immutable';
END $$;

--
-- Name: end_unstarted_run(uuid); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.end_unstarted_run(run uuid) RETURNS void
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  UPDATE runs u SET status = 'cancelled', ended_at = statement_timestamp(), error_code = r.reason
  FROM run_requests r
  WHERE u.id = run AND r.id = run AND u.tenant_id = app_tenant_id() AND r.tenant_id = app_tenant_id()
    AND u.status = 'running' AND r.status = 'cancelled'
$$;

--
-- Name: event_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.event_candidates(max_events integer) RETURNS TABLE(tenant_id uuid, event_id uuid, endpoint_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT ranked.tenant_id, ranked.id, ranked.endpoint_id FROM (
    SELECT e.tenant_id, e.id, e.endpoint_id, e.received_at,
           row_number() OVER (PARTITION BY e.tenant_id ORDER BY e.received_at, e.id) AS rank
      FROM public.inbound_events e
     WHERE e.status = 'pending' AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= now())
  ) ranked
  ORDER BY ranked.rank, ranked.received_at, ranked.id
  LIMIT max_events
$$;

--
-- Name: event_candidates(integer, uuid[], uuid[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.event_candidates(max_events integer, busy_endpoints uuid[], busy_tenants uuid[]) RETURNS TABLE(tenant_id uuid, event_id uuid, endpoint_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT ranked.tenant_id, ranked.id, ranked.endpoint_id FROM (
    SELECT e.tenant_id, e.id, e.endpoint_id, e.received_at,
           row_number() OVER (PARTITION BY e.tenant_id ORDER BY e.received_at, e.id) AS rank
      FROM public.inbound_events e
     WHERE e.status = 'pending' AND (e.next_attempt_at IS NULL OR e.next_attempt_at <= now())
       AND NOT (e.endpoint_id = ANY(coalesce(busy_endpoints, '{}'::uuid[])))
       AND NOT (e.tenant_id = ANY(coalesce(busy_tenants, '{}'::uuid[])))
       AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = e.tenant_id AND f.item_id = e.id AND f.kind = 'match' AND (f.held_at IS NOT NULL OR f.due_at > now()))
  ) ranked
  ORDER BY ranked.rank, ranked.received_at, ranked.id
  LIMIT max_events
$$;

--
-- Name: incarnation_miss_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.incarnation_miss_candidates(max_rows integer) RETURNS TABLE(tenant_id uuid, temporal_id text)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT tenant_id, temporal_id FROM schedule_incarnations
  WHERE retired_at IS NULL AND (backfilled OR unpause_sent_at IS NOT NULL OR landed_paused IS FALSE)
    AND (misses_checked_at IS NULL OR misses_checked_at < statement_timestamp() - interval '4 minutes')
  ORDER BY misses_tried_at NULLS FIRST, temporal_id
  LIMIT max_rows
$$;

--
-- Name: ingress_admit(uuid, bigint, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_admit(p_tenant uuid, p_weight bigint, p_events integer) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_mine bigint;
    v_all bigint;
    v_active integer;
    v_room bigint;
    v_share bigint;
    v_single boolean := p_events = 1;
BEGIN
    SELECT outstanding, active INTO v_all, v_active FROM ingress_budget WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ingress_budget_missing' USING ERRCODE = 'DPB01';
    END IF;
    SELECT coalesce((SELECT outstanding FROM ingress_outstanding WHERE tenant_id = p_tenant), 0) INTO v_mine;
    v_room := ingress_room();
    IF NOT v_single AND p_weight > floor(v_room / 2.0) THEN
        RETURN -1;
    END IF;
    IF v_all + p_weight > v_room THEN
        RETURN v_all + p_weight - v_room;
    END IF;
    v_share := floor(v_room::numeric / (v_active + CASE WHEN v_mine = 0 THEN 1 ELSE 0 END + 1));
    IF v_mine + p_weight > v_share AND NOT (v_mine = 0 AND v_single) THEN
        RETURN v_mine + p_weight - v_share;
    END IF;
    IF v_all + p_weight > v_room - v_share AND NOT (v_all = 0 AND v_single) THEN
        RETURN v_all + p_weight - (v_room - v_share);
    END IF;
    PERFORM ingress_credit(p_tenant, p_weight);
    RETURN 0;
END
$$;

--
-- Name: ingress_budget_bounded(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_budget_bounded() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_now bigint := (SELECT outstanding FROM ingress_budget WHERE id = 1);
BEGIN
    IF v_now > ingress_limit()
       AND v_now > coalesce(nullif(current_setting('dewpoint.ingress_before', true), '')::bigint, 0) THEN
        RAISE EXCEPTION 'the ingress budget would pass its limit' USING ERRCODE = 'DPB02';
    END IF;
    RETURN NULL;
END
$$;

--
-- Name: ingress_budget_drift(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_budget_drift() RETURNS TABLE(counted bigint, actual bigint)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT (SELECT b.outstanding FROM ingress_budget b WHERE b.id = 1),
         (SELECT coalesce(sum(e.credit), 0) FROM inbound_events e WHERE e.status = 'pending')::bigint
         + (SELECT count(*) FROM run_requests r WHERE r.source = 'webhook' AND r.status IN ('queued', 'starting'))
$$;

--
-- Name: ingress_credit(uuid, bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_credit(p_tenant uuid, p_delta bigint) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_was bigint;
    v_now bigint;
BEGIN
    IF p_delta = 0 THEN
        RETURN;
    END IF;
    PERFORM 1 FROM ingress_budget WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN  -- the migration's row, never deleted: counting nothing is never right
        RAISE EXCEPTION 'ingress_budget_missing' USING ERRCODE = 'DPB01';
    END IF;
    PERFORM ingress_started();
    SELECT outstanding INTO v_was FROM ingress_outstanding WHERE tenant_id = p_tenant;
    IF NOT FOUND THEN
        IF p_delta < 0 THEN
            RETURN;
        END IF;
        v_was := 0;
        INSERT INTO ingress_outstanding (tenant_id, outstanding) VALUES (p_tenant, p_delta);
    ELSE
        UPDATE ingress_outstanding SET outstanding = greatest(v_was + p_delta, 0) WHERE tenant_id = p_tenant;
    END IF;
    v_now := greatest(v_was + p_delta, 0);
    UPDATE ingress_budget SET outstanding = greatest(outstanding + (v_now - v_was), 0),
        active = greatest(active + CASE WHEN v_was = 0 AND v_now > 0 THEN 1 WHEN v_was > 0 AND v_now = 0 THEN -1
                                        ELSE 0 END, 0)
     WHERE id = 1;
END
$$;

--
-- Name: ingress_environment(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_environment() RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT environment FROM public.platform_settings WHERE id = 1
$$;

--
-- Name: ingress_event_settled(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_event_settled() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
    PERFORM ingress_credit(OLD.tenant_id, -coalesce(OLD.credit, 0));
    RETURN NULL;
END
$$;

--
-- Name: ingress_limit(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_limit() RETURNS bigint
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT CASE WHEN p.ingress_starts_per_s IS NULL OR p.ingress_headroom IS NULL OR p.ingress_queue_wait_s IS NULL
              THEN 50000::bigint
              ELSE greatest(40, floor(p.ingress_starts_per_s * p.ingress_headroom
                                                      * p.ingress_queue_wait_s))::bigint END
    FROM platform_settings p WHERE p.id = 1
$$;

--
-- Name: ingress_matched(bigint, bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_matched(p_credit bigint, p_requests bigint) RETURNS boolean
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_all bigint;
BEGIN
    IF p_requests <= p_credit THEN
        RETURN true;
    END IF;
    SELECT outstanding INTO v_all FROM ingress_budget WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'ingress_budget_missing' USING ERRCODE = 'DPB01';
    END IF;
    RETURN v_all + (p_requests - p_credit) <= ingress_limit();
END
$$;

--
-- Name: ingress_request_queued(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_request_queued() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
    PERFORM ingress_credit(NEW.tenant_id, 1);
    RETURN NULL;
END
$$;

--
-- Name: ingress_request_settled(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_request_settled() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
    PERFORM ingress_credit(OLD.tenant_id, -1);
    RETURN NULL;
END
$$;

--
-- Name: ingress_room(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_room() RETURNS bigint
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT ingress_limit() - 19
$$;

--
-- Name: ingress_started(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_started() RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
    IF coalesce(current_setting('dewpoint.ingress_before', true), '') = '' THEN
        PERFORM set_config('dewpoint.ingress_before', (SELECT outstanding FROM ingress_budget WHERE id = 1)::text,
                           true);
    END IF;
END
$$;

--
-- Name: ingress_tenant_gone(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.ingress_tenant_gone() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_was bigint;
BEGIN
    PERFORM 1 FROM ingress_budget WHERE id = 1 FOR UPDATE;
    PERFORM ingress_started();
    DELETE FROM ingress_outstanding WHERE tenant_id = OLD.tenant_id RETURNING outstanding INTO v_was;
    IF FOUND THEN
        UPDATE ingress_budget SET outstanding = greatest(outstanding - v_was, 0),
            active = greatest(active - CASE WHEN v_was > 0 THEN 1 ELSE 0 END, 0) WHERE id = 1;
    END IF;
    RETURN NULL;
END
$$;

--
-- Name: orphan_subruns(interval, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.orphan_subruns(grace interval, max_rows integer) RETURNS TABLE(tenant_id uuid, run_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT c.tenant_id, c.id FROM runs c JOIN runs r ON r.id = c.root_run_id AND r.tenant_id = c.tenant_id
  WHERE c.status = 'running' AND c.parent_run_id IS NOT NULL AND r.status <> 'running'
    AND r.ended_at < statement_timestamp() - grace
    AND (c.next_check_at IS NULL OR c.next_check_at <= statement_timestamp())
    AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = c.tenant_id AND f.item_id = c.id AND f.kind = 'subrun' AND (f.held_at IS NOT NULL OR f.due_at > now()))
  ORDER BY c.next_check_at NULLS FIRST, r.ended_at, c.id
  LIMIT max_rows
$$;

--
-- Name: platform_settings_recorded_once(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.platform_settings_recorded_once() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'the platform settings are never removed';
            END IF;
            IF NEW.environment <> OLD.environment OR NEW.temporal_namespace <> OLD.temporal_namespace THEN
                RAISE EXCEPTION 'the environment and the Temporal namespace are recorded once';
            END IF;
            RETURN NEW;
        END $$;

--
-- Name: plugin_call_candidates(text[], text[], text[], integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.plugin_call_candidates(refs text[], types text[], hashes text[], max_calls integer) RETURNS TABLE(tenant_id uuid, id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT due.tenant_id, due.id FROM (
    SELECT c.tenant_id, c.id, c.created_at,
           row_number() OVER (PARTITION BY c.tenant_id ORDER BY c.created_at, c.id) AS turn
    FROM plugin_calls c
    WHERE c.expires_at > now()
      AND (c.state = 'pending' OR (c.state = 'claimed' AND c.lease_until <= now()))
      AND ((c.kind = 'options' AND c.node_ref = ANY(refs)) OR (c.kind = 'verify' AND c.connection_type = ANY(types)))
      AND (c.type_hash IS NULL OR c.type_hash = ANY(hashes))
  ) due
  ORDER BY due.turn, due.created_at, due.id
  LIMIT max_calls
$$;

--
-- Name: plugin_calls_sweep(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.plugin_calls_sweep() RETURNS integer
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  WITH gone AS (DELETE FROM plugin_calls WHERE expires_at < now() - interval '60 seconds' RETURNING 1)
  SELECT count(*)::integer FROM gone
$$;

--
-- Name: reconcile_candidates(interval, interval, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.reconcile_candidates(grace interval, recheck interval, max_rows integer) RETURNS TABLE(tenant_id uuid, request_id uuid, kind text)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT c.tenant_id, c.request_id, c.kind FROM (
    SELECT r.tenant_id, r.id AS request_id, 'starting'::text AS kind, r.starting_at AS since
    FROM run_requests r
    WHERE r.status = 'starting' AND r.starting_at < statement_timestamp() - grace
    UNION ALL
    SELECT r.tenant_id, r.id, 'open', u.queued_at
    FROM run_requests r JOIN runs u ON u.id = r.id
    WHERE r.status = 'started' AND u.status = 'running'
    UNION ALL
    SELECT s.tenant_id, s.run_id, 'slot', s.reserved_at
    FROM run_slots s JOIN runs u ON u.id = s.run_id JOIN run_requests r ON r.id = s.run_id
    WHERE r.status <> 'starting' AND u.status <> 'running'
  ) c JOIN run_requests q ON q.id = c.request_id
  WHERE (q.checked_at IS NULL OR q.checked_at < statement_timestamp() - recheck)
    AND NOT EXISTS (SELECT 1 FROM work_failures f WHERE f.tenant_id = c.tenant_id AND f.item_id = c.request_id AND f.kind = 'reconcile_' || c.kind AND (f.held_at IS NOT NULL OR f.due_at > now()))
  ORDER BY q.checked_at NULLS FIRST, c.since, c.request_id
  LIMIT max_rows
$$;

--
-- Name: record_inbound_events(uuid, text, bigint, uuid[], bytea[], integer[], bytea[], bytea[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.record_inbound_events(p_endpoint uuid, p_refusal text, p_bytes_read bigint, p_ids uuid[], p_sealed bytea[], p_key_versions integer[], p_dedupe bytea[], p_digests bytea[]) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    v_environment text;
    v_tenant uuid;
    e public.webhook_endpoints%ROWTYPE;
    c public.tenant_event_counters%ROWTYPE;
    v_n integer := coalesce(cardinality(p_ids), 0);
    v_refusal text := p_refusal;
    v_sealed bigint := 0;
    v_bytes bigint;
    v_events integer;
    v_now timestamptz;
    v_wait double precision;
    v_budget double precision;
    v_fanout integer;
    v_event_rate double precision;
    v_weight bigint;
    v_short bigint;
    v_new integer[] := '{}';
    v_new_bytes bigint := 0;
    v_duplicates integer := 0;
    v_found bytea;
    v_seen boolean;
    i integer;
    j integer;
BEGIN
    SELECT environment, ingress_starts_per_s * ingress_headroom INTO v_environment, v_budget
      FROM public.platform_settings WHERE id = 1;
    IF v_environment IS DISTINCT FROM 'development' THEN  -- a gated prototype until 2b-4 (the owner's ruling 8)
        RETURN jsonb_build_object('outcome', 'environment');
    END IF;
    SELECT tenant_id INTO v_tenant FROM public.webhook_endpoints WHERE id = p_endpoint;  -- an endpoint's never changes
    IF NOT FOUND THEN
        RETURN jsonb_build_object('outcome', 'unknown');
    END IF;
    -- The lock order: the tenant's keypair lock (shared), the endpoint's row, the
    -- tenant's counter row.
    PERFORM pg_advisory_xact_lock_shared(hashtextextended('dewpoint:event-key:' || v_tenant::text, 0));
    SELECT * INTO e FROM public.webhook_endpoints WHERE id = p_endpoint FOR UPDATE;
    IF NOT e.enabled THEN
        RETURN jsonb_build_object('outcome', 'unknown');
    END IF;
    INSERT INTO public.tenant_event_counters (tenant_id) VALUES (v_tenant) ON CONFLICT (tenant_id) DO NOTHING;
    SELECT * INTO c FROM public.tenant_event_counters WHERE tenant_id = v_tenant FOR UPDATE;

    -- The attempt's shape, checked here whatever the caller says (the owner's M1 check).
    IF v_refusal IS NULL THEN
        IF v_n = 0 OR v_n > 500
            OR cardinality(p_sealed) IS DISTINCT FROM v_n OR cardinality(p_key_versions) IS DISTINCT FROM v_n
            OR cardinality(p_dedupe) IS DISTINCT FROM v_n OR cardinality(p_digests) IS DISTINCT FROM v_n THEN
            v_refusal := 'malformed';
        ELSIF EXISTS (SELECT 1 FROM unnest(p_ids, p_sealed, p_key_versions, p_dedupe, p_digests) AS x(id, s, v, d, g)
                      WHERE x.id IS NULL OR x.s IS NULL OR x.v IS NULL OR (x.d IS NULL) <> (x.g IS NULL)
                         OR octet_length(x.d) <> 32 OR octet_length(x.g) <> 32
                         OR octet_length(x.s) < 65 OR substring(x.s from 1 for 1) <> '\x01'::bytea
                         OR substring(x.s from 2 for 4) <> int4send(x.v))
              OR (SELECT count(DISTINCT x) FROM unnest(p_ids) AS x) <> v_n THEN
            v_refusal := 'malformed';
        ELSE
            SELECT coalesce(sum(octet_length(x)), 0) INTO v_sealed FROM unnest(p_sealed) AS x;
            -- Canonical bytes are at most 4.5 times the raw body (a float like `1e15` grows to
            -- `1000000000000000.0`), and sealing adds 65 bytes an event: every permitted body fits.
            IF v_sealed > 5 * e.body_limit::bigint + 128 * v_n THEN
                v_refusal := 'too_large';
            ELSIF EXISTS (SELECT 1 FROM unnest(p_key_versions) AS k(v) WHERE k.v NOT IN
                          (SELECT t.version FROM public.tenant_event_keys t WHERE t.tenant_id = v_tenant)) THEN
                v_refusal := 'key_retired';  -- retired since ingress sealed to it: retryable
            END IF;
        END IF;
    ELSIF v_refusal NOT IN ('too_large', 'malformed') THEN
        v_refusal := 'malformed';
    END IF;
    v_bytes := greatest(coalesce(p_bytes_read, 0), v_sealed, 0);
    v_events := CASE WHEN v_refusal IS NULL THEN v_n ELSE 0 END;

    -- An event becomes a request for each of its endpoint's enabled bindings: its credit, and the endpoint's
    -- event rate once the deployment's capacity is set (the headroom's share of its measured starts divided by
    -- them; a rate configured lower stays)
    SELECT greatest(count(*), 1) INTO v_fanout FROM public.trigger_bindings b
     WHERE b.tenant_id = v_tenant AND b.endpoint_id = p_endpoint AND b.enabled;
    v_event_rate := e.event_per_s;
    IF v_budget IS NOT NULL THEN
        v_event_rate := least(v_event_rate, v_budget / v_fanout);
    END IF;

    -- The rate limits, by the clock as it is now, after the locks: refill, then spend before deciding anything else,
    -- and keep what's spent.
    v_now := clock_timestamp();
    e.request_tokens := least(e.request_burst, e.request_tokens + e.request_per_s * extract(epoch FROM v_now - e.refilled_at));
    e.event_tokens := least(e.event_burst, e.event_tokens + v_event_rate * extract(epoch FROM v_now - e.refilled_at));
    e.byte_tokens := least(e.byte_burst, e.byte_tokens + e.byte_per_s * extract(epoch FROM v_now - e.refilled_at));
    c.event_tokens := least(c.event_burst, c.event_tokens + c.event_per_s * extract(epoch FROM v_now - c.refilled_at));
    c.byte_tokens := least(c.byte_burst, c.byte_tokens + c.byte_per_s * extract(epoch FROM v_now - c.refilled_at));
    v_wait := greatest(
        (1 - e.request_tokens) / e.request_per_s,
        (v_events - e.event_tokens) / v_event_rate,
        (v_bytes - e.byte_tokens) / e.byte_per_s,
        (v_events - c.event_tokens) / c.event_per_s,
        (v_bytes - c.byte_tokens) / c.byte_per_s,
        0
    );
    IF v_wait > 0 THEN  -- short of a token: nothing spent, only the refill kept
        UPDATE public.webhook_endpoints SET request_tokens = e.request_tokens, event_tokens = e.event_tokens,
            byte_tokens = e.byte_tokens, refilled_at = v_now WHERE id = p_endpoint;
        UPDATE public.tenant_event_counters SET event_tokens = c.event_tokens, byte_tokens = c.byte_tokens,
            refilled_at = v_now WHERE tenant_id = v_tenant;
        RETURN jsonb_build_object('outcome', 'rate_limited', 'retry_after', greatest(1, ceil(v_wait))::integer);
    END IF;
    UPDATE public.webhook_endpoints SET request_tokens = e.request_tokens - 1, event_tokens = e.event_tokens - v_events,
        byte_tokens = e.byte_tokens - v_bytes, refilled_at = v_now WHERE id = p_endpoint;
    UPDATE public.tenant_event_counters SET event_tokens = c.event_tokens - v_events,
        byte_tokens = c.byte_tokens - v_bytes, refilled_at = v_now WHERE tenant_id = v_tenant;
    IF v_refusal IS NOT NULL THEN
        RETURN jsonb_build_object('outcome', v_refusal);
    END IF;

    -- Duplicates and reused ids: a plain read of committed events (ingress never locks an existing event row).
    FOR i IN 1 .. v_n LOOP
        IF p_dedupe[i] IS NULL THEN
            v_new := v_new || i;
            CONTINUE;
        END IF;
        v_seen := false;
        FOR j IN 1 .. i - 1 LOOP
            IF p_dedupe[j] = p_dedupe[i] THEN
                IF p_digests[j] <> p_digests[i] THEN
                    RETURN jsonb_build_object('outcome', 'event_id_reused');
                END IF;
                v_seen := true;
                EXIT;
            END IF;
        END LOOP;
        IF v_seen THEN
            v_duplicates := v_duplicates + 1;
            CONTINUE;
        END IF;
        SELECT content_digest INTO v_found FROM public.inbound_events
         WHERE tenant_id = v_tenant AND endpoint_id = p_endpoint AND dedupe_key = p_dedupe[i];
        IF FOUND THEN
            IF v_found <> p_digests[i] THEN
                RETURN jsonb_build_object('outcome', 'event_id_reused');
            END IF;
            v_duplicates := v_duplicates + 1;
        ELSE
            v_new := v_new || i;
        END IF;
    END LOOP;
    SELECT coalesce(sum(octet_length(p_sealed[k])), 0) INTO v_new_bytes FROM unnest(v_new) AS k;

    -- The retained caps first (nothing frees them before 2b-4), then the pending quotas; duplicates bypass both.
    IF e.retained_events + cardinality(v_new) > e.retained_events_max OR e.retained_bytes + v_new_bytes > e.retained_bytes_max
        OR c.retained_events + cardinality(v_new) > c.retained_events_max OR c.retained_bytes + v_new_bytes > c.retained_bytes_max THEN
        RETURN jsonb_build_object('outcome', 'retained_full');
    END IF;
    IF e.pending_events + cardinality(v_new) > e.pending_events_max OR e.pending_bytes + v_new_bytes > e.pending_bytes_max
        OR c.pending_events + cardinality(v_new) > c.pending_events_max OR c.pending_bytes + v_new_bytes > c.pending_bytes_max THEN
        RETURN jsonb_build_object('outcome', 'quota_exceeded', 'retry_after', 30);
    END IF;

    -- The deployment's budget: the new events' credit admitted, or nothing stored (the owner's ruling on the M3
    -- checkpoint 4)
    IF cardinality(v_new) > 0 THEN
        v_weight := cardinality(v_new)::bigint * v_fanout;
        v_short := public.ingress_admit(v_tenant, v_weight, cardinality(v_new));
        IF v_short < 0 THEN  -- it could never fit: no retry helps it
            RETURN jsonb_build_object('outcome', 'over_limit');
        END IF;
        IF v_short > 0 THEN
            RETURN jsonb_build_object('outcome', 'backlog_full', 'retry_after', CASE WHEN v_budget IS NULL THEN 30
                ELSE greatest(1, least(60, ceil(v_short / v_budget)))::integer END);
        END IF;
    END IF;
    INSERT INTO public.inbound_events (id, tenant_id, endpoint_id, dedupe_key, content_digest, key_version, sealed, size_bytes, credit)
    SELECT p_ids[k], v_tenant, p_endpoint, p_dedupe[k], p_digests[k], p_key_versions[k], p_sealed[k], octet_length(p_sealed[k]), v_fanout
      FROM unnest(v_new) AS k;
    UPDATE public.webhook_endpoints SET pending_events = pending_events + cardinality(v_new),
        pending_bytes = pending_bytes + v_new_bytes, retained_events = retained_events + cardinality(v_new),
        retained_bytes = retained_bytes + v_new_bytes WHERE id = p_endpoint;
    UPDATE public.tenant_event_counters SET pending_events = pending_events + cardinality(v_new),
        pending_bytes = pending_bytes + v_new_bytes, retained_events = retained_events + cardinality(v_new),
        retained_bytes = retained_bytes + v_new_bytes WHERE tenant_id = v_tenant;
    RETURN jsonb_build_object('outcome', 'recorded', 'accepted', cardinality(v_new), 'duplicates', v_duplicates);
END
$$;

--
-- Name: recount_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.recount_candidates(max_tenants integer) RETURNS TABLE(tenant_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT c.tenant_id FROM public.tenant_event_counters c
   WHERE c.recounted_at IS NULL OR c.recounted_at <= now() - interval '10 minutes'
   ORDER BY c.recount_tried_at NULLS FIRST, c.recounted_at NULLS FIRST, c.tenant_id
   LIMIT max_tenants
$$;

--
-- Name: resolve_webhook_endpoint(uuid); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.resolve_webhook_endpoint(p_endpoint uuid) RETURNS TABLE(tenant_id uuid, enabled boolean, auth_kind text, bearer_digest bytea, hmac_secret bytea, signature_header text, timestamp_header text, tolerance_s integer, allowlist cidr[], body_limit integer, id_source text, id_pointer text, id_header text, events_pointer text, dedupe_key bytea, key_version integer, public_key bytea)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT e.tenant_id, e.enabled, e.auth_kind, e.bearer_digest, e.hmac_secret,
           e.signature_header, e.timestamp_header, e.tolerance_s, e.allowlist, e.body_limit, e.id_source,
           e.id_pointer, e.id_header, e.events_pointer, e.dedupe_key, k.version, k.public_key
      FROM public.webhook_endpoints e
      LEFT JOIN LATERAL (
          SELECT version, public_key FROM public.tenant_event_keys
           WHERE tenant_event_keys.tenant_id = e.tenant_id ORDER BY version DESC LIMIT 1
      ) k ON true
     WHERE e.id = p_endpoint
$$;

--
-- Name: retention_sweep_summary(bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.retention_sweep_summary(p_sweep bigint, OUT tenants bigint, OUT unaudited bigint, OUT failed boolean, OUT lag_s double precision) RETURNS record
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT count(*) FILTER (WHERE audited_at IS NOT NULL), count(*) FILTER (WHERE audited_at IS NULL),
         coalesce(bool_or(failed), false), coalesce(max(lag_s), 0)
  FROM retention_sweep_tenants WHERE sweep_id = p_sweep
$$;

--
-- Name: retention_sweep_unaudited(bigint); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.retention_sweep_unaudited(p_sweep bigint) RETURNS SETOF uuid
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT tenant_id FROM retention_sweep_tenants WHERE sweep_id = p_sweep AND audited_at IS NULL ORDER BY tenant_id
$$;

--
-- Name: runs_set_root(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.runs_set_root() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.parent_run_id IS NULL THEN
    NEW.root_run_id := NEW.id;
  ELSE
    SELECT root_run_id INTO NEW.root_run_id FROM runs WHERE id = NEW.parent_run_id AND tenant_id = NEW.tenant_id;
    -- a parent that isn't a run of the tenant: the parent's key refuses the row, a foreign-key violation
    NEW.root_run_id := COALESCE(NEW.root_run_id, NEW.parent_run_id);
  END IF;
  RETURN NEW;
END $$;

--
-- Name: runs_tree_fixed(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.runs_tree_fixed() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  IF NEW.root_run_id IS DISTINCT FROM OLD.root_run_id OR NEW.parent_run_id IS DISTINCT FROM OLD.parent_run_id THEN
    RAISE EXCEPTION 'a run''s tree never changes';
  END IF;
  RETURN NEW;
END $$;

--
-- Name: schedule_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_candidates(max_schedules integer) RETURNS TABLE(tenant_id uuid, schedule_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT s.tenant_id, s.id FROM schedules s
    WHERE s.generation > s.synced_generation
      AND (s.sync_error_at IS NULL OR s.sync_error_at < statement_timestamp() - interval '60 seconds')
    ORDER BY s.sync_visited_at NULLS FIRST, s.updated_at, s.id
    LIMIT max_schedules
$$;

--
-- Name: schedule_inventoried(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_inventoried() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    SET row_security TO 'off'
    AS $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM schedule_inventory_cutover) THEN
    INSERT INTO schedule_incarnations (temporal_id, tenant_id, schedule_id, number, misses, backfilled)
    VALUES ('t:' || NEW.tenant_id || ':sched:' || NEW.id, NEW.tenant_id, NEW.id, 0, NEW.misses, true)
    ON CONFLICT (temporal_id) DO NOTHING;
    INSERT INTO schedule_intervals (tenant_id, schedule_id, temporal_id, kind, starts_at, ends_at, class, reason)
    VALUES (NEW.tenant_id, NEW.id, 't:' || NEW.tenant_id || ':sched:' || NEW.id, 'creation', NEW.created_at,
            statement_timestamp(), 'unknown', 'before_migration')
    ON CONFLICT (temporal_id, kind) DO NOTHING;
  END IF;
  RETURN NULL;
END $$;

--
-- Name: schedule_inventory_capture(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_inventory_capture() RETURNS text
    LANGUAGE sql STABLE
    SET search_path TO 'public', 'pg_temp'
    AS $$
  SELECT t.oid::text || ':' || t.xmin::text || ':' || t.tgenabled::text FROM pg_trigger t
  WHERE t.tgrelid = 'public.schedules'::regclass AND t.tgname = 'schedules_inventoried'
$$;

--
-- Name: schedule_inventory_catch_up(uuid, integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_inventory_catch_up(after uuid, max_rows integer) RETURNS TABLE(last_id uuid, seen integer, caught integer, refreshed integer)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    SET row_security TO 'off'
    AS $$
DECLARE
  v_ids uuid[];
  v_seen integer;
  v_caught integer;
  v_refreshed integer;
BEGIN
  IF EXISTS (SELECT 1 FROM schedule_inventory_cutover) THEN
    RAISE EXCEPTION 'the schedule inventory''s cutover is recorded already';
  END IF;
  SELECT array_agg(id ORDER BY id) INTO v_ids
  FROM (SELECT id FROM schedules WHERE id > after ORDER BY id LIMIT max_rows) b;
  v_seen := coalesce(array_length(v_ids, 1), 0);
  IF v_seen = 0 THEN
    RETURN QUERY SELECT NULL::uuid, 0, 0, 0;
    RETURN;
  END IF;
  INSERT INTO schedule_incarnations (temporal_id, tenant_id, schedule_id, number, misses, backfilled)
  SELECT 't:' || s.tenant_id || ':sched:' || s.id, s.tenant_id, s.id, 0, s.misses, true FROM schedules s
  WHERE s.id = ANY (v_ids) AND NOT EXISTS (SELECT 1 FROM schedule_incarnations i WHERE i.schedule_id = s.id)
  ON CONFLICT (temporal_id) DO NOTHING;
  GET DIAGNOSTICS v_caught = ROW_COUNT;
  INSERT INTO schedule_intervals (tenant_id, schedule_id, temporal_id, kind, starts_at, ends_at, class, reason)
  SELECT i.tenant_id, i.schedule_id, i.temporal_id, 'creation', s.created_at, i.recorded_at, 'unknown',
         'before_migration'
  FROM schedule_incarnations i JOIN schedules s ON s.id = i.schedule_id
  WHERE i.schedule_id = ANY (v_ids) AND i.backfilled
    AND NOT EXISTS (SELECT 1 FROM schedule_intervals v WHERE v.temporal_id = i.temporal_id AND v.kind = 'creation')
  ON CONFLICT (temporal_id, kind) DO NOTHING;
  UPDATE schedule_incarnations i SET misses = s.misses FROM schedules s
  WHERE i.schedule_id = s.id AND s.id = ANY (v_ids) AND i.backfilled AND s.misses > i.misses;
  GET DIAGNOSTICS v_refreshed = ROW_COUNT;
  RETURN QUERY SELECT v_ids[v_seen], v_seen, v_caught, v_refreshed;
END $$;

--
-- Name: schedule_inventory_cutover_record(text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_inventory_cutover_record(capture text) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    SET row_security TO 'off'
    AS $$
BEGIN
  LOCK TABLE schedules IN SHARE ROW EXCLUSIVE MODE;
  IF EXISTS (SELECT 1 FROM schedule_inventory_cutover) THEN
    RETURN 'recorded_already';
  END IF;
  IF schedule_inventory_capture() IS DISTINCT FROM capture THEN
    RETURN 'capture_changed';
  END IF;
  IF capture IS NULL OR right(capture, 1) NOT IN ('O', 'A') THEN
    RETURN 'capture_off';
  END IF;
  INSERT INTO schedule_inventory_cutover DEFAULT VALUES;
  RETURN 'recorded';
END $$;

--
-- Name: schedule_miss_candidates(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.schedule_miss_candidates(max_schedules integer) RETURNS TABLE(tenant_id uuid, schedule_id uuid)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT s.tenant_id, s.id FROM schedules s
    WHERE s.deleted_at IS NULL AND s.synced_generation > 0
      AND (s.misses_checked_at IS NULL OR s.misses_checked_at < statement_timestamp() - interval '5 minutes')
    ORDER BY s.misses_checked_at NULLS FIRST, s.id
    LIMIT max_schedules
$$;

--
-- Name: set_ingress_capacity(jsonb); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.set_ingress_capacity(patch jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
DECLARE
    p platform_settings%ROWTYPE;
    v_before jsonb;
    v_outstanding bigint;
BEGIN
    SELECT * INTO p FROM platform_settings WHERE id = 1 FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'the deployment''s environment is not recorded';
    END IF;
    v_before := jsonb_build_object('starts_per_s', p.ingress_starts_per_s, 'headroom', p.ingress_headroom,
                                   'queue_wait_s', p.ingress_queue_wait_s);
    IF patch ? 'starts_per_s' THEN p.ingress_starts_per_s := (patch->>'starts_per_s')::double precision; END IF;
    IF patch ? 'headroom' THEN p.ingress_headroom := (patch->>'headroom')::double precision; END IF;
    IF patch ? 'queue_wait_s' THEN p.ingress_queue_wait_s := (patch->>'queue_wait_s')::integer; END IF;
    -- Production ingress enabled (a production deployment with its runs on, until D14's own switch) keeps a whole
    -- capacity: never development's rates by an unset (the owner's ruling on the M3 checkpoint 3)
    IF p.environment = 'production' AND p.production_runs AND (p.ingress_starts_per_s IS NULL
        OR p.ingress_headroom IS NULL OR p.ingress_queue_wait_s IS NULL) THEN
        RAISE EXCEPTION 'production ingress needs its whole capacity' USING ERRCODE = 'DPC01';
    END IF;
    -- Never a limit below the work already outstanding (the owner's ruling on the M3 checkpoint 5): under the
    -- budget's row, so an admission in flight is waited for and counted, and none starts meanwhile
    SELECT outstanding INTO v_outstanding FROM ingress_budget WHERE id = 1 FOR UPDATE;
    UPDATE platform_settings SET ingress_starts_per_s = p.ingress_starts_per_s, ingress_headroom = p.ingress_headroom,
        ingress_queue_wait_s = p.ingress_queue_wait_s WHERE id = 1;
    IF v_outstanding > ingress_limit() THEN
        RAISE EXCEPTION 'the ingress limit would be below the work outstanding' USING ERRCODE = 'DPC02';
    END IF;
    RETURN jsonb_build_object('before', v_before, 'after', jsonb_build_object(
        'starts_per_s', p.ingress_starts_per_s, 'headroom', p.ingress_headroom, 'queue_wait_s', p.ingress_queue_wait_s));
END
$$;

--
-- Name: stray_incarnations(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.stray_incarnations(max_rows integer) RETURNS TABLE(tenant_id uuid, temporal_id text)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
    SELECT i.tenant_id, i.temporal_id FROM schedule_incarnations i
    WHERE (i.checked_at IS NULL OR i.checked_at < statement_timestamp() - interval '1 hour')
      AND NOT EXISTS (
        SELECT 1 FROM schedules s WHERE s.id = i.schedule_id AND s.deleted_at IS NULL
        AND i.number = (SELECT max(j.number) FROM schedule_incarnations j WHERE j.schedule_id = i.schedule_id))
    ORDER BY i.checked_at NULLS FIRST, i.temporal_id
    LIMIT max_rows
$$;

--
-- Name: work_failures_clear(text[], uuid[], uuid[]); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.work_failures_clear(names text[], tenants uuid[], items uuid[]) RETURNS integer
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    SET row_security TO 'off'
    AS $$
  WITH gone AS (
    DELETE FROM work_failures f USING unnest(tenants, items) AS done(tenant_id, item_id)
     WHERE f.tenant_id = done.tenant_id AND f.item_id = done.item_id AND f.kind = ANY(names)
    RETURNING 1
  )
  SELECT count(*)::integer FROM gone
$$;

--
-- Name: work_settled_clear(integer); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.work_settled_clear(max_rows integer) RETURNS integer
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    SET row_security TO 'off'
    AS $$
  WITH failures AS (
    DELETE FROM work_failures f WHERE (f.tenant_id, f.item_id, f.kind) IN (
      SELECT w.tenant_id, w.item_id, w.kind FROM work_failures w WHERE NOT (CASE w.kind
          WHEN 'dispatch' THEN EXISTS (SELECT 1 FROM run_requests q WHERE q.id = w.item_id AND q.tenant_id = w.tenant_id
                                         AND q.status = 'queued')
          WHEN 'reconcile_starting' THEN EXISTS (SELECT 1 FROM run_requests q WHERE q.id = w.item_id
                                                   AND q.tenant_id = w.tenant_id AND q.status = 'starting')
          WHEN 'reconcile_open' THEN EXISTS (SELECT 1 FROM run_requests q JOIN runs u ON u.id = q.id
                                               WHERE q.id = w.item_id AND q.tenant_id = w.tenant_id
                                                 AND q.status = 'started' AND u.status = 'running')
          WHEN 'reconcile_slot' THEN EXISTS (SELECT 1 FROM run_slots t WHERE t.run_id = w.item_id
                                               AND t.tenant_id = w.tenant_id)
          WHEN 'cancel' THEN EXISTS (SELECT 1 FROM run_requests q JOIN runs u ON u.id = q.id
                                       WHERE q.id = w.item_id AND q.tenant_id = w.tenant_id AND q.status = 'started'
                                         AND q.cancel_requested_at IS NOT NULL AND q.cancel_sent_at IS NULL
                                         AND u.status = 'running')
          WHEN 'match' THEN EXISTS (SELECT 1 FROM inbound_events e WHERE e.id = w.item_id AND e.tenant_id = w.tenant_id
                                      AND e.status = 'pending')
          WHEN 'subrun' THEN EXISTS (SELECT 1 FROM runs u WHERE u.id = w.item_id AND u.tenant_id = w.tenant_id
                                       AND u.status = 'running')
          ELSE true END) LIMIT max_rows)
    RETURNING 1
  )
  SELECT count(*)::integer FROM failures
$$;

--
-- Name: workflow_versions_immutable(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.workflow_versions_immutable() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'public', 'pg_temp'
    AS $$
BEGIN
  RAISE EXCEPTION 'workflow_versions rows are immutable';
END $$;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: audit_anchors; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_anchors (
    id bigint NOT NULL,
    scope text NOT NULL,
    seq bigint NOT NULL,
    hash bytea NOT NULL,
    anchored_at timestamp with time zone DEFAULT now() NOT NULL,
    sink text NOT NULL,
    sink_ref text NOT NULL
);

--
-- Name: audit_anchors_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_anchors_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: audit_anchors_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audit_anchors_id_seq OWNED BY public.audit_anchors.id;

--
-- Name: audit_checkpoints; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_checkpoints (
    scope text NOT NULL,
    seq bigint NOT NULL,
    hash bytea NOT NULL,
    sink text NOT NULL,
    sink_ref text NOT NULL,
    anchored_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.audit_checkpoints FORCE ROW LEVEL SECURITY;

--
-- Name: audit_log; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.audit_log (
    seq bigint NOT NULL,
    scope text NOT NULL,
    tenant_id uuid,
    actor_id uuid,
    action text NOT NULL,
    target_type text DEFAULT ''::text NOT NULL,
    target_id text DEFAULT ''::text NOT NULL,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone NOT NULL,
    prev_hash bytea NOT NULL,
    hash bytea NOT NULL
);

--
-- Name: audit_log_seq_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.audit_log_seq_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: audit_log_seq_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.audit_log_seq_seq OWNED BY public.audit_log.seq;

--
-- Name: auth_throttle; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.auth_throttle (
    kind character varying(20) NOT NULL,
    key character varying(320) NOT NULL,
    failures integer DEFAULT 0 NOT NULL,
    window_start timestamp with time zone NOT NULL,
    locked_until timestamp with time zone
);

--
-- Name: cel_profiles; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.cel_profiles (
    profile character varying(120) NOT NULL,
    state character varying(16) DEFAULT 'active'::character varying NOT NULL,
    state_changed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT cel_profiles_state CHECK (((state)::text = ANY (ARRAY[('active'::character varying)::text, ('deprecated'::character varying)::text, ('retired'::character varying)::text])))
);

--
-- Name: claim_grants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.claim_grants (
    claim_id uuid NOT NULL,
    run_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    granted_by uuid NOT NULL,
    root_run_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.claim_grants FORCE ROW LEVEL SECURITY;

--
-- Name: connections; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.connections (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    type character varying(64) NOT NULL,
    name character varying(100) NOT NULL,
    config jsonb NOT NULL,
    secret_ct bytea,
    revision integer DEFAULT 1 NOT NULL,
    status character varying(20) DEFAULT 'unverified'::character varying NOT NULL,
    status_detail character varying(40) DEFAULT ''::character varying NOT NULL,
    privilege character varying(40),
    last_verified_at timestamp with time zone,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.connections FORCE ROW LEVEL SECURITY;

--
-- Name: csv_mappings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.csv_mappings (
    workflow_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    mapping bytea NOT NULL,
    saved_by uuid NOT NULL,
    saved_against uuid NOT NULL,
    saved_at timestamp with time zone DEFAULT now() NOT NULL,
    stale_at timestamp with time zone
);

ALTER TABLE ONLY public.csv_mappings FORCE ROW LEVEL SECURITY;

--
-- Name: csv_uploads; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.csv_uploads (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    owner_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    staged bytea,
    file_digest bytea NOT NULL,
    digest_key_version integer NOT NULL,
    size_bytes integer NOT NULL,
    row_count integer NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    consumed_by uuid,
    consumed_at timestamp with time zone,
    CONSTRAINT csv_uploads_consumed CHECK (((consumed_by IS NULL) = (consumed_at IS NULL))),
    CONSTRAINT csv_uploads_expiry CHECK ((expires_at > created_at)),
    CONSTRAINT csv_uploads_staged_until_consumed CHECK (((consumed_by IS NULL) = (staged IS NOT NULL)))
);

ALTER TABLE ONLY public.csv_uploads FORCE ROW LEVEL SECURITY;

--
-- Name: current_build; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.current_build (
    id smallint NOT NULL,
    build_id text NOT NULL,
    engine_abi integer NOT NULL,
    observed_at timestamp with time zone NOT NULL,
    CONSTRAINT current_build_one_row CHECK ((id = 1))
);

--
-- Name: current_build_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.current_build_id_seq
    AS smallint
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: current_build_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.current_build_id_seq OWNED BY public.current_build.id;

--
-- Name: data_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.data_keys (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    version integer NOT NULL,
    wrapped_key bytea NOT NULL,
    kek_id character varying(64) NOT NULL,
    active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    tenant_id uuid NOT NULL
);

ALTER TABLE ONLY public.data_keys FORCE ROW LEVEL SECURITY;

--
-- Name: dispatcher_reports; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.dispatcher_reports (
    instance_id uuid NOT NULL,
    kind character varying(16) NOT NULL,
    build_id text NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    reported_at timestamp with time zone DEFAULT now() NOT NULL,
    details jsonb DEFAULT '{}'::jsonb NOT NULL,
    CONSTRAINT dispatcher_reports_kind CHECK (((kind)::text = ANY (ARRAY[('dispatcher'::character varying)::text, ('reconciler'::character varying)::text])))
);

--
-- Name: draft_snapshots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.draft_snapshots (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    draft_revision integer NOT NULL,
    graph jsonb NOT NULL,
    node_refs text[] NOT NULL,
    engine_abi integer NOT NULL,
    cel_profile character varying(120) NOT NULL,
    connection_ids uuid[] DEFAULT '{}'::uuid[] NOT NULL,
    subflow_version_ids jsonb DEFAULT '{}'::jsonb NOT NULL,
    failure_handler_version_id uuid,
    input_schema jsonb NOT NULL,
    output_schema jsonb NOT NULL,
    vars_schema jsonb NOT NULL,
    expressions jsonb DEFAULT '[]'::jsonb NOT NULL,
    tainted_sites jsonb DEFAULT '[]'::jsonb NOT NULL,
    output_taint jsonb,
    declassified jsonb DEFAULT '[]'::jsonb NOT NULL,
    open_scopes_cap integer,
    loop_depth integer,
    closure_version_ids uuid[] NOT NULL,
    closure_workflow_ids uuid[] NOT NULL,
    closure_node_refs text[] NOT NULL,
    closure_cel_profiles text[] NOT NULL,
    closure_depth integer NOT NULL,
    graph_hash character varying(64) NOT NULL,
    version_hash character varying(64) NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.draft_snapshots FORCE ROW LEVEL SECURITY;

--
-- Name: egress_allowlist; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.egress_allowlist (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    network cidr NOT NULL,
    port_low integer,
    port_high integer,
    tenant_id uuid,
    note character varying(200) DEFAULT ''::character varying NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT egress_allowlist_not_everything CHECK ((masklen((network)::inet) > 0)),
    CONSTRAINT egress_allowlist_port_pair CHECK (((port_low IS NULL) = (port_high IS NULL))),
    CONSTRAINT egress_allowlist_port_range CHECK (((port_low IS NULL) OR ((port_low >= 1) AND (port_low <= 65535) AND ((port_high >= port_low) AND (port_high <= 65535)))))
);

ALTER TABLE ONLY public.egress_allowlist FORCE ROW LEVEL SECURITY;

--
-- Name: inbound_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.inbound_events (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    endpoint_id uuid NOT NULL,
    dedupe_key bytea,
    content_digest bytea,
    key_version integer NOT NULL,
    sealed bytea NOT NULL,
    size_bytes integer NOT NULL,
    status character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    reason character varying(64),
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone,
    request_count integer,
    received_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    credit smallint,
    CONSTRAINT inbound_events_ended CHECK ((((status)::text = 'pending'::text) = (ended_at IS NULL))),
    CONSTRAINT inbound_events_identity CHECK (((dedupe_key IS NULL) = (content_digest IS NULL))),
    CONSTRAINT inbound_events_size CHECK ((size_bytes = octet_length(sealed))),
    CONSTRAINT inbound_events_status CHECK (((status)::text = ANY (ARRAY[('pending'::character varying)::text, ('matched'::character varying)::text, ('unmatched'::character varying)::text, ('cancelled'::character varying)::text, ('dead'::character varying)::text])))
);

ALTER TABLE ONLY public.inbound_events FORCE ROW LEVEL SECURITY;

--
-- Name: ingress_budget; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ingress_budget (
    id smallint NOT NULL,
    outstanding bigint DEFAULT '0'::bigint NOT NULL,
    active integer DEFAULT 0 NOT NULL,
    CONSTRAINT ingress_budget_counts CHECK (((outstanding >= 0) AND (active >= 0))),
    CONSTRAINT ingress_budget_one CHECK ((id = 1))
);

--
-- Name: ingress_budget_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.ingress_budget_id_seq
    AS smallint
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: ingress_budget_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.ingress_budget_id_seq OWNED BY public.ingress_budget.id;

--
-- Name: ingress_outstanding; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.ingress_outstanding (
    tenant_id uuid NOT NULL,
    outstanding bigint DEFAULT '0'::bigint NOT NULL,
    CONSTRAINT ingress_outstanding_counts CHECK ((outstanding >= 0))
);

--
-- Name: memberships; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.memberships (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    user_id uuid NOT NULL,
    role character varying(20) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT ck_memberships_role CHECK (((role)::text = ANY (ARRAY[('owner'::character varying)::text, ('admin'::character varying)::text, ('editor'::character varying)::text, ('operator'::character varying)::text, ('viewer'::character varying)::text])))
);

ALTER TABLE ONLY public.memberships FORCE ROW LEVEL SECURITY;

--
-- Name: node_type_versions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.node_type_versions (
    type character varying(120) NOT NULL,
    version integer NOT NULL,
    plugin character varying(41) NOT NULL,
    kind character varying(16) NOT NULL,
    manifest jsonb NOT NULL,
    contract_hash character varying(64) NOT NULL,
    state character varying(16) DEFAULT 'active'::character varying NOT NULL,
    state_changed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT node_type_versions_state CHECK (((state)::text = ANY (ARRAY[('active'::character varying)::text, ('deprecated'::character varying)::text, ('retired'::character varying)::text])))
);

--
-- Name: platform_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.platform_keys (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    version integer NOT NULL,
    wrapped_key bytea NOT NULL,
    kek_id character varying(64) NOT NULL,
    active boolean DEFAULT true NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: platform_settings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.platform_settings (
    id smallint DEFAULT '1'::smallint NOT NULL,
    environment character varying(16) NOT NULL,
    temporal_namespace text NOT NULL,
    production_runs boolean DEFAULT false NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    max_concurrent_runs smallint DEFAULT '5'::smallint NOT NULL,
    ingress_starts_per_s double precision,
    ingress_headroom double precision,
    ingress_queue_wait_s integer,
    CONSTRAINT platform_ingress_headroom CHECK (((ingress_headroom > (0)::double precision) AND (ingress_headroom <= (1)::double precision))),
    CONSTRAINT platform_ingress_queue_wait CHECK ((ingress_queue_wait_s > 0)),
    CONSTRAINT platform_ingress_starts CHECK (((ingress_starts_per_s > (0)::double precision) AND (ingress_starts_per_s < 'Infinity'::double precision))),
    CONSTRAINT platform_settings_environment CHECK (((environment)::text = ANY (ARRAY[('production'::character varying)::text, ('development'::character varying)::text]))),
    CONSTRAINT platform_settings_max_concurrent CHECK ((max_concurrent_runs > 0)),
    CONSTRAINT platform_settings_namespace CHECK ((temporal_namespace <> ''::text)),
    CONSTRAINT platform_settings_one_row CHECK ((id = 1))
);

--
-- Name: plugin_calls; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.plugin_calls (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    kind character varying(16) NOT NULL,
    node_ref character varying(140),
    field character varying(64),
    connection_type character varying(83),
    connection_id uuid,
    connection_revision integer,
    type_hash character varying(64),
    query character varying(200) DEFAULT ''::character varying NOT NULL,
    state character varying(16) DEFAULT 'pending'::character varying NOT NULL,
    claim_token uuid,
    lease_until timestamp with time zone,
    expires_at timestamp with time zone NOT NULL,
    result_ct bytea,
    error character varying(64),
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT plugin_calls_claim CHECK ((((state)::text = 'claimed'::text) = ((claim_token IS NOT NULL) AND (lease_until IS NOT NULL)))),
    CONSTRAINT plugin_calls_done CHECK ((((state)::text <> 'done'::text) OR (result_ct IS NOT NULL))),
    CONSTRAINT plugin_calls_failed CHECK ((((state)::text <> 'failed'::text) OR (error IS NOT NULL))),
    CONSTRAINT plugin_calls_kind CHECK (((kind)::text = ANY (ARRAY[('options'::character varying)::text, ('verify'::character varying)::text]))),
    CONSTRAINT plugin_calls_options CHECK ((((kind)::text = 'options'::text) = ((node_ref IS NOT NULL) AND (field IS NOT NULL)))),
    CONSTRAINT plugin_calls_revision CHECK (((connection_id IS NULL) = ((connection_revision IS NULL) AND (type_hash IS NULL)))),
    CONSTRAINT plugin_calls_state CHECK (((state)::text = ANY (ARRAY[('pending'::character varying)::text, ('claimed'::character varying)::text, ('done'::character varying)::text, ('failed'::character varying)::text]))),
    CONSTRAINT plugin_calls_type_hash CHECK (((connection_revision IS NULL) = (type_hash IS NULL))),
    CONSTRAINT plugin_calls_verify CHECK ((((kind)::text = 'verify'::text) = ((connection_type IS NOT NULL) AND (connection_id IS NOT NULL))))
);

ALTER TABLE ONLY public.plugin_calls FORCE ROW LEVEL SECURITY;

--
-- Name: plugin_manifests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.plugin_manifests (
    name character varying(41) NOT NULL,
    version character varying(64) NOT NULL,
    sdk_version character varying(32) NOT NULL,
    manifest jsonb NOT NULL,
    synced_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: rate_buckets; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rate_buckets (
    tenant_id uuid NOT NULL,
    scope character varying(200) NOT NULL,
    capacity double precision NOT NULL,
    refill_per_s double precision NOT NULL,
    tokens double precision NOT NULL,
    refilled_at timestamp with time zone NOT NULL,
    blocked_until timestamp with time zone,
    CONSTRAINT rate_buckets_positive CHECK (((capacity > (0)::double precision) AND (refill_per_s > (0)::double precision))),
    CONSTRAINT rate_buckets_tokens CHECK (((tokens >= (0)::double precision) AND (tokens <= capacity)))
);

ALTER TABLE ONLY public.rate_buckets FORCE ROW LEVEL SECURITY;

--
-- Name: rate_scope_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.rate_scope_keys (
    tenant_id uuid NOT NULL,
    sealed bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.rate_scope_keys FORCE ROW LEVEL SECURITY;

--
-- Name: recovery_codes; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.recovery_codes (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id uuid NOT NULL,
    code_hash text NOT NULL,
    used_at timestamp with time zone
);

--
-- Name: retention_sweep_tenants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.retention_sweep_tenants (
    sweep_id bigint NOT NULL,
    tenant_id uuid NOT NULL,
    runs bigint DEFAULT '0'::bigint NOT NULL,
    requests bigint DEFAULT '0'::bigint NOT NULL,
    events bigint DEFAULT '0'::bigint NOT NULL,
    csv_uploads bigint DEFAULT '0'::bigint NOT NULL,
    schedules bigint DEFAULT '0'::bigint NOT NULL,
    lag_s double precision,
    failed boolean DEFAULT false NOT NULL,
    audited_at timestamp with time zone
);

ALTER TABLE ONLY public.retention_sweep_tenants FORCE ROW LEVEL SECURITY;

--
-- Name: retention_sweeps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.retention_sweeps (
    id bigint NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    succeeded boolean,
    tenants integer,
    lag_s double precision,
    CONSTRAINT retention_sweeps_ended CHECK (((ended_at IS NULL) = (succeeded IS NULL)))
);

--
-- Name: retention_sweeps_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.retention_sweeps ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.retention_sweeps_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

--
-- Name: run_duration_limits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_duration_limits (
    days integer NOT NULL,
    first_recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT run_duration_limits_days CHECK ((days > 0))
);

--
-- Name: run_duration_limits_days_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.run_duration_limits_days_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;

--
-- Name: run_duration_limits_days_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.run_duration_limits_days_seq OWNED BY public.run_duration_limits.days;

--
-- Name: run_inputs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_inputs (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    owner_run_id uuid NOT NULL,
    root_run_id uuid NOT NULL,
    sensitive_pointers jsonb NOT NULL,
    ciphertext bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    pointer text,
    role character varying(16) DEFAULT 'claim'::character varying NOT NULL,
    CONSTRAINT run_inputs_role CHECK (((((role)::text = 'claim'::text) AND (pointer IS NOT NULL)) OR (((role)::text = ANY (ARRAY[('envelope'::character varying)::text, ('csv'::character varying)::text, ('names'::character varying)::text])) AND (pointer IS NULL))))
);

ALTER TABLE ONLY public.run_inputs FORCE ROW LEVEL SECURITY;

--
-- Name: run_requests; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_requests (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    workflow_version_id uuid,
    source character varying(16) NOT NULL,
    actor_id uuid,
    mode character varying(16) NOT NULL,
    idempotency_key character varying(255) NOT NULL,
    digest bytea NOT NULL,
    digest_key_version integer NOT NULL,
    status character varying(16) NOT NULL,
    reason character varying(64),
    attempts integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp with time zone DEFAULT now() NOT NULL,
    queued_at timestamp with time zone DEFAULT now() NOT NULL,
    ended_at timestamp with time zone,
    cancel_requested_at timestamp with time zone,
    envelope_id uuid,
    envelope_role character varying(16) DEFAULT 'envelope'::character varying NOT NULL,
    starting_at timestamp with time zone,
    checked_at timestamp with time zone,
    cancel_sent_at timestamp with time zone,
    cancel_tried_at timestamp with time zone,
    start_request_id uuid,
    sends integer DEFAULT 0 NOT NULL,
    draft_snapshot_id uuid,
    target_step_id uuid,
    draft_revision integer,
    admission_checks jsonb,
    rerun_of uuid,
    trigger_id uuid,
    CONSTRAINT run_requests_draft_shape CHECK ((((draft_snapshot_id IS NULL) AND (target_step_id IS NULL) AND (draft_revision IS NULL) AND (admission_checks IS NULL)) OR ((draft_snapshot_id IS NOT NULL) AND ((mode)::text = 'simulate'::text) AND (draft_revision IS NOT NULL)))),
    CONSTRAINT run_requests_ended CHECK ((((status)::text = ANY (ARRAY[('cancelled'::character varying)::text, ('refused'::character varying)::text, ('dead'::character varying)::text])) = (ended_at IS NOT NULL))),
    CONSTRAINT run_requests_envelope_iff_admitted CHECK ((((status)::text = 'refused'::text) = (envelope_id IS NULL))),
    CONSTRAINT run_requests_envelope_role CHECK (((envelope_role)::text = 'envelope'::text)),
    CONSTRAINT run_requests_frozen CHECK (((num_nonnulls(workflow_version_id, draft_snapshot_id) <= 1) AND (((status)::text = 'refused'::text) OR (num_nonnulls(workflow_version_id, draft_snapshot_id) = 1)))),
    CONSTRAINT run_requests_mode CHECK (((mode)::text = ANY (ARRAY[('live'::character varying)::text, ('simulate'::character varying)::text]))),
    CONSTRAINT run_requests_source CHECK (((source)::text = ANY (ARRAY[('manual'::character varying)::text, ('rerun'::character varying)::text, ('schedule'::character varying)::text, ('webhook'::character varying)::text, ('dev'::character varying)::text]))),
    CONSTRAINT run_requests_starting_since CHECK ((((status)::text <> 'starting'::text) OR (starting_at IS NOT NULL))),
    CONSTRAINT run_requests_status CHECK (((status)::text = ANY (ARRAY[('queued'::character varying)::text, ('starting'::character varying)::text, ('started'::character varying)::text, ('cancelled'::character varying)::text, ('refused'::character varying)::text, ('dead'::character varying)::text]))),
    CONSTRAINT run_requests_values CHECK (((octet_length(digest) = 32) AND (attempts >= 0)))
);

ALTER TABLE ONLY public.run_requests FORCE ROW LEVEL SECURITY;

--
-- Name: run_secret_index; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_secret_index (
    root_run_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    version integer NOT NULL,
    string_count integer NOT NULL,
    byte_count integer NOT NULL,
    ciphertext bytea NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT run_secret_index_counts CHECK (((version >= 1) AND (string_count >= 0) AND (byte_count >= 0)))
);

ALTER TABLE ONLY public.run_secret_index FORCE ROW LEVEL SECURITY;

--
-- Name: run_slots; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_slots (
    run_id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    reserved_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.run_slots FORCE ROW LEVEL SECURITY;

--
-- Name: run_step_connections; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_step_connections (
    tenant_id uuid NOT NULL,
    run_id uuid NOT NULL,
    step_id uuid NOT NULL,
    iteration_key text NOT NULL,
    attempt integer NOT NULL,
    connection_id uuid NOT NULL,
    type character varying(64) NOT NULL,
    name character varying(100) NOT NULL,
    revision integer NOT NULL,
    context jsonb DEFAULT '{}'::jsonb NOT NULL,
    opened_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.run_step_connections FORCE ROW LEVEL SECURITY;

--
-- Name: run_steps; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.run_steps (
    tenant_id uuid NOT NULL,
    run_id uuid NOT NULL,
    step_id uuid NOT NULL,
    iteration_key text NOT NULL,
    attempt integer NOT NULL,
    node_key character varying(63) NOT NULL,
    status character varying(16) NOT NULL,
    started_at timestamp with time zone,
    ended_at timestamp with time zone,
    input_preview jsonb,
    output_preview jsonb,
    error_code text,
    error_message text,
    outcome character varying(16),
    cel_mode character varying(16),
    effect_preview jsonb,
    CONSTRAINT run_steps_cel_mode CHECK (((cel_mode)::text = ANY (ARRAY[('local'::character varying)::text, ('activity'::character varying)::text]))),
    CONSTRAINT run_steps_outcome CHECK (((outcome)::text = ANY (ARRAY[('applied'::character varying)::text, ('simulated'::character varying)::text, ('outcome_unknown'::character varying)::text]))),
    CONSTRAINT run_steps_status CHECK (((status)::text = ANY (ARRAY[('running'::character varying)::text, ('succeeded'::character varying)::text, ('failed'::character varying)::text, ('cancelled'::character varying)::text, ('skipped'::character varying)::text, ('not_started'::character varying)::text])))
);

ALTER TABLE ONLY public.run_steps FORCE ROW LEVEL SECURITY;

--
-- Name: runs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.runs (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    workflow_version_id uuid,
    mode character varying(16) NOT NULL,
    status character varying(32) NOT NULL,
    started_at timestamp with time zone,
    ended_at timestamp with time zone,
    error_code text,
    error_message text,
    iterations integer DEFAULT 0 NOT NULL,
    started_by uuid,
    kind character varying(32) DEFAULT 'run'::character varying NOT NULL,
    parent_run_id uuid,
    parent_step_id uuid,
    parent_iteration_key text,
    queued_at timestamp with time zone DEFAULT now() NOT NULL,
    root_run_id uuid NOT NULL,
    checked_at timestamp with time zone,
    next_check_at timestamp with time zone,
    unconfirmed_batches jsonb,
    draft_snapshot_id uuid,
    target_step_id uuid,
    CONSTRAINT runs_draft_shape CHECK ((((draft_snapshot_id IS NULL) AND (target_step_id IS NULL)) OR ((draft_snapshot_id IS NOT NULL) AND ((mode)::text = 'simulate'::text)))),
    CONSTRAINT runs_frozen CHECK ((num_nonnulls(workflow_version_id, draft_snapshot_id) = 1)),
    CONSTRAINT runs_kind CHECK (((kind)::text = ANY (ARRAY[('run'::character varying)::text, ('subflow'::character varying)::text, ('failure_handler'::character varying)::text]))),
    CONSTRAINT runs_mode CHECK (((mode)::text = ANY (ARRAY[('live'::character varying)::text, ('simulate'::character varying)::text]))),
    CONSTRAINT runs_parent CHECK ((((kind)::text = 'run'::text) = (parent_run_id IS NULL))),
    CONSTRAINT runs_status CHECK (((status)::text = ANY (ARRAY[('running'::character varying)::text, ('succeeded'::character varying)::text, ('failed'::character varying)::text, ('cancelled'::character varying)::text, ('deadline_exceeded'::character varying)::text])))
);

ALTER TABLE ONLY public.runs FORCE ROW LEVEL SECURITY;

--
-- Name: schedule_incarnations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schedule_incarnations (
    temporal_id text NOT NULL,
    tenant_id uuid NOT NULL,
    schedule_id uuid NOT NULL,
    number integer NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    misses bigint DEFAULT '0'::bigint NOT NULL,
    backfilled boolean DEFAULT false NOT NULL,
    generation bigint,
    created_at timestamp with time zone,
    landed_generation bigint,
    landed_row_generation bigint,
    landed_at timestamp with time zone,
    landed_paused boolean,
    unpause_sent_at timestamp with time zone,
    seen_at timestamp with time zone,
    checked_at timestamp with time zone,
    misses_checked_at timestamp with time zone,
    retired_at timestamp with time zone,
    misses_tried_at timestamp with time zone
);

ALTER TABLE ONLY public.schedule_incarnations FORCE ROW LEVEL SECURITY;

--
-- Name: schedule_intervals; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schedule_intervals (
    id bigint NOT NULL,
    tenant_id uuid NOT NULL,
    schedule_id uuid NOT NULL,
    temporal_id text NOT NULL,
    kind text NOT NULL,
    starts_at timestamp with time zone NOT NULL,
    ends_at timestamp with time zone NOT NULL,
    class text NOT NULL,
    missed integer,
    reason text NOT NULL,
    recorded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT schedule_intervals_class CHECK ((class = ANY (ARRAY['certainly_missed'::text, 'intentionally_disabled'::text, 'possibly_missed'::text, 'unknown'::text]))),
    CONSTRAINT schedule_intervals_counted CHECK (((missed IS NOT NULL) = (class = ANY (ARRAY['certainly_missed'::text, 'intentionally_disabled'::text])))),
    CONSTRAINT schedule_intervals_kind CHECK ((kind = ANY (ARRAY['creation'::text, 'lost'::text, 'deleted'::text])))
);

ALTER TABLE ONLY public.schedule_intervals FORCE ROW LEVEL SECURITY;

--
-- Name: schedule_intervals_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.schedule_intervals ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY (
    SEQUENCE NAME public.schedule_intervals_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

--
-- Name: schedule_inventory_cutover; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schedule_inventory_cutover (
    id smallint DEFAULT '1'::smallint NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT schedule_inventory_cutover_once CHECK ((id = 1))
);

--
-- Name: schedules; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.schedules (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    cron text,
    every_s integer,
    offset_s integer DEFAULT 0 NOT NULL,
    time_zone text DEFAULT 'UTC'::text NOT NULL,
    catchup_window_s integer DEFAULT 600 NOT NULL,
    mode character varying(16) NOT NULL,
    input bytea,
    enabled boolean DEFAULT true NOT NULL,
    generation bigint DEFAULT '1'::bigint NOT NULL,
    synced_generation bigint DEFAULT '0'::bigint NOT NULL,
    misses bigint DEFAULT '0'::bigint NOT NULL,
    misses_checked_at timestamp with time zone,
    sync_error character varying(64),
    sync_error_at timestamp with time zone,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    deleted_at timestamp with time zone,
    action_key_version integer,
    creation_misses integer DEFAULT 0 NOT NULL,
    sync_visited_at timestamp with time zone,
    names bytea,
    CONSTRAINT schedules_catchup CHECK (((catchup_window_s >= 60) AND (catchup_window_s <= 86400))),
    CONSTRAINT schedules_interval CHECK (((every_s IS NULL) OR (every_s >= 60))),
    CONSTRAINT schedules_mode CHECK (((mode)::text = ANY (ARRAY[('live'::character varying)::text, ('simulate'::character varying)::text]))),
    CONSTRAINT schedules_offset CHECK (((offset_s >= 0) AND ((every_s IS NULL) OR (offset_s < every_s)))),
    CONSTRAINT schedules_synced CHECK ((synced_generation <= generation)),
    CONSTRAINT schedules_timing CHECK (((cron IS NULL) <> (every_s IS NULL))),
    CONSTRAINT schedules_tombstone CHECK (((deleted_at IS NULL) = (input IS NOT NULL)))
);

ALTER TABLE ONLY public.schedules FORCE ROW LEVEL SECURITY;

--
-- Name: sessions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.sessions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    token_hash bytea NOT NULL,
    user_id uuid NOT NULL,
    state character varying(20) NOT NULL,
    auth_methods character varying[] DEFAULT '{}'::character varying[] NOT NULL,
    csrf_token character varying(64) NOT NULL,
    created_at timestamp with time zone NOT NULL,
    last_seen_at timestamp with time zone NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    reauth_at timestamp with time zone,
    ip inet,
    user_agent character varying(400)
);

--
-- Name: step_outputs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.step_outputs (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    owner_run_id uuid NOT NULL,
    root_run_id uuid NOT NULL,
    sensitive_pointers jsonb NOT NULL,
    ciphertext bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    kind character varying(16) NOT NULL,
    step_id uuid,
    iteration_key text,
    attempt integer,
    CONSTRAINT step_outputs_kind CHECK (((kind)::text = ANY (ARRAY[('output'::character varying)::text, ('cel'::character varying)::text, ('derived'::character varying)::text, ('filter'::character varying)::text, ('spill'::character varying)::text, ('segment'::character varying)::text])))
);

ALTER TABLE ONLY public.step_outputs FORCE ROW LEVEL SECURITY;

--
-- Name: tenant_event_counters; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_event_counters (
    tenant_id uuid NOT NULL,
    event_per_s double precision DEFAULT '10'::double precision NOT NULL,
    event_burst bigint DEFAULT '5000'::bigint NOT NULL,
    event_tokens double precision DEFAULT '5000'::double precision NOT NULL,
    byte_per_s double precision DEFAULT '10485760'::double precision NOT NULL,
    byte_burst bigint DEFAULT '52428800'::bigint NOT NULL,
    byte_tokens double precision DEFAULT '52428800'::double precision NOT NULL,
    refilled_at timestamp with time zone DEFAULT now() NOT NULL,
    pending_events bigint DEFAULT '0'::bigint NOT NULL,
    pending_bytes bigint DEFAULT '0'::bigint NOT NULL,
    retained_events bigint DEFAULT '0'::bigint NOT NULL,
    retained_bytes bigint DEFAULT '0'::bigint NOT NULL,
    pending_events_max bigint DEFAULT '50000'::bigint NOT NULL,
    pending_bytes_max bigint DEFAULT '268435456'::bigint NOT NULL,
    retained_events_max bigint DEFAULT '250000'::bigint NOT NULL,
    retained_bytes_max bigint DEFAULT '1073741824'::bigint NOT NULL,
    recounted_at timestamp with time zone,
    recount_tried_at timestamp with time zone,
    CONSTRAINT tenant_event_counters_bursts CHECK (((event_per_s > (0)::double precision) AND (byte_per_s > (0)::double precision) AND (event_burst >= 500) AND (byte_burst >= 26278400))),
    CONSTRAINT tenant_event_counters_counters CHECK (((pending_events >= 0) AND (pending_bytes >= 0) AND (retained_events >= 0) AND (retained_bytes >= 0)))
);

ALTER TABLE ONLY public.tenant_event_counters FORCE ROW LEVEL SECURITY;

--
-- Name: tenant_event_keys; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_event_keys (
    tenant_id uuid NOT NULL,
    version integer NOT NULL,
    public_key bytea NOT NULL,
    private_sealed bytea NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT tenant_event_keys_public CHECK ((octet_length(public_key) = 32)),
    CONSTRAINT tenant_event_keys_version CHECK ((version >= 1))
);

ALTER TABLE ONLY public.tenant_event_keys FORCE ROW LEVEL SECURITY;

--
-- Name: tenant_retention; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_retention (
    tenant_id uuid NOT NULL,
    runs_days integer DEFAULT 30 NOT NULL,
    updated_by uuid,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT tenant_retention_bounds CHECK (((runs_days >= 1) AND (runs_days <= 365)))
);

ALTER TABLE ONLY public.tenant_retention FORCE ROW LEVEL SECURITY;

--
-- Name: tenant_run_limits; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenant_run_limits (
    tenant_id uuid NOT NULL,
    max_concurrent smallint,
    CONSTRAINT tenant_run_limits_positive CHECK (((max_concurrent IS NULL) OR (max_concurrent > 0)))
);

ALTER TABLE ONLY public.tenant_run_limits FORCE ROW LEVEL SECURITY;

--
-- Name: tenants; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tenants (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    name character varying(200) NOT NULL,
    slug character varying(63) NOT NULL,
    require_passkey boolean DEFAULT false NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE ONLY public.tenants FORCE ROW LEVEL SECURITY;

--
-- Name: tick_cutover; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.tick_cutover (
    id smallint DEFAULT '1'::smallint NOT NULL,
    at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT tick_cutover_once CHECK ((id = 1))
);

--
-- Name: trigger_bindings; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.trigger_bindings (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    endpoint_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    filter jsonb DEFAULT '[]'::jsonb NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT trigger_bindings_filter CHECK (((jsonb_typeof(filter) = 'array'::text) AND (jsonb_array_length(filter) <= 8)))
);

ALTER TABLE ONLY public.trigger_bindings FORCE ROW LEVEL SECURITY;

--
-- Name: user_mfa; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.user_mfa (
    user_id uuid NOT NULL,
    totp_secret_ct bytea,
    totp_confirmed_at timestamp with time zone,
    last_totp_step integer,
    totp_pending_ct bytea,
    totp_pending_expires_at timestamp with time zone
);

--
-- Name: users; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.users (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    email character varying(320) NOT NULL,
    password_hash text NOT NULL,
    is_platform_admin boolean DEFAULT false NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    password_changed_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: webauthn_challenges; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webauthn_challenges (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    challenge bytea NOT NULL,
    user_id uuid,
    purpose character varying(20) NOT NULL,
    expires_at timestamp with time zone NOT NULL
);

--
-- Name: webauthn_credentials; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webauthn_credentials (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    user_id uuid NOT NULL,
    credential_id bytea NOT NULL,
    public_key bytea NOT NULL,
    sign_count integer DEFAULT 0 NOT NULL,
    transports character varying[] DEFAULT '{}'::character varying[] NOT NULL,
    name character varying(100) NOT NULL,
    last_used_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: webhook_endpoints; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.webhook_endpoints (
    id uuid NOT NULL,
    tenant_id uuid NOT NULL,
    name text NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    auth_kind character varying(16) NOT NULL,
    bearer_digest bytea,
    hmac_secret bytea,
    signature_header text,
    timestamp_header text,
    tolerance_s integer DEFAULT 300 NOT NULL,
    allowlist cidr[] DEFAULT '{}'::cidr[] NOT NULL,
    body_limit integer DEFAULT 1048576 NOT NULL,
    id_source character varying(16) DEFAULT 'none'::character varying NOT NULL,
    id_pointer text,
    id_header text,
    events_pointer text,
    dedupe_key bytea NOT NULL,
    request_per_s double precision DEFAULT '20'::double precision NOT NULL,
    request_burst bigint DEFAULT '100'::bigint NOT NULL,
    request_tokens double precision DEFAULT '100'::double precision NOT NULL,
    event_per_s double precision DEFAULT '10'::double precision NOT NULL,
    event_burst bigint DEFAULT '1000'::bigint NOT NULL,
    event_tokens double precision DEFAULT '1000'::double precision NOT NULL,
    byte_per_s double precision DEFAULT '2097152'::double precision NOT NULL,
    byte_burst bigint DEFAULT '10485760'::bigint NOT NULL,
    byte_tokens double precision DEFAULT '10485760'::double precision NOT NULL,
    refilled_at timestamp with time zone DEFAULT now() NOT NULL,
    pending_events bigint DEFAULT '0'::bigint NOT NULL,
    pending_bytes bigint DEFAULT '0'::bigint NOT NULL,
    retained_events bigint DEFAULT '0'::bigint NOT NULL,
    retained_bytes bigint DEFAULT '0'::bigint NOT NULL,
    pending_events_max bigint DEFAULT '10000'::bigint NOT NULL,
    pending_bytes_max bigint DEFAULT '67108864'::bigint NOT NULL,
    retained_events_max bigint DEFAULT '100000'::bigint NOT NULL,
    retained_bytes_max bigint DEFAULT '536870912'::bigint NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    trigger_key text,
    CONSTRAINT webhook_endpoints_auth_kind CHECK (((auth_kind)::text = ANY (ARRAY[('bearer'::character varying)::text, ('hmac'::character varying)::text]))),
    CONSTRAINT webhook_endpoints_bearer CHECK ((((auth_kind)::text = 'bearer'::text) = (bearer_digest IS NOT NULL))),
    CONSTRAINT webhook_endpoints_body_limit CHECK (((body_limit >= 1) AND (body_limit <= 5242880))),
    CONSTRAINT webhook_endpoints_bursts CHECK (((event_burst >= 500) AND (byte_burst >= GREATEST(((5 * (body_limit)::bigint) + 64000), (5242880)::bigint)))),
    CONSTRAINT webhook_endpoints_counters CHECK (((pending_events >= 0) AND (pending_bytes >= 0) AND (retained_events >= 0) AND (retained_bytes >= 0))),
    CONSTRAINT webhook_endpoints_hmac CHECK ((((auth_kind)::text = 'hmac'::text) = ((hmac_secret IS NOT NULL) AND (signature_header IS NOT NULL) AND (timestamp_header IS NOT NULL)))),
    CONSTRAINT webhook_endpoints_id_header CHECK ((((id_source)::text = 'header'::text) = (id_header IS NOT NULL))),
    CONSTRAINT webhook_endpoints_id_pointer CHECK ((((id_source)::text = 'pointer'::text) = (id_pointer IS NOT NULL))),
    CONSTRAINT webhook_endpoints_id_source CHECK (((id_source)::text = ANY (ARRAY[('pointer'::character varying)::text, ('header'::character varying)::text, ('none'::character varying)::text]))),
    CONSTRAINT webhook_endpoints_rates CHECK (((request_per_s > (0)::double precision) AND (event_per_s > (0)::double precision) AND (byte_per_s > (0)::double precision) AND (request_burst >= 1))),
    CONSTRAINT webhook_endpoints_tolerance CHECK (((tolerance_s >= 60) AND (tolerance_s <= 900)))
);

ALTER TABLE ONLY public.webhook_endpoints FORCE ROW LEVEL SECURITY;

--
-- Name: work_failures; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.work_failures (
    tenant_id uuid NOT NULL,
    kind character varying(32) NOT NULL,
    item_id uuid NOT NULL,
    errors integer NOT NULL,
    last_error character varying(100) NOT NULL,
    due_at timestamp with time zone NOT NULL,
    held_at timestamp with time zone,
    CONSTRAINT work_failures_errors CHECK ((errors > 0)),
    CONSTRAINT work_failures_kind CHECK (((kind)::text = ANY (ARRAY[('dispatch'::character varying)::text, ('reconcile_starting'::character varying)::text, ('reconcile_open'::character varying)::text, ('reconcile_slot'::character varying)::text, ('cancel'::character varying)::text, ('match'::character varying)::text, ('subrun'::character varying)::text])))
);

ALTER TABLE ONLY public.work_failures FORCE ROW LEVEL SECURITY;

--
-- Name: worker_instances; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.worker_instances (
    instance_id uuid NOT NULL,
    build_id text NOT NULL,
    capabilities text[] NOT NULL,
    healthy boolean NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    checked_at timestamp with time zone DEFAULT now() NOT NULL
);

--
-- Name: workflow_versions; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workflow_versions (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    workflow_id uuid NOT NULL,
    number integer NOT NULL,
    graph jsonb NOT NULL,
    node_refs text[] NOT NULL,
    engine_abi integer NOT NULL,
    cel_profile character varying(120) NOT NULL,
    connection_ids uuid[] DEFAULT '{}'::uuid[] NOT NULL,
    subflow_version_ids jsonb DEFAULT '{}'::jsonb NOT NULL,
    failure_handler_version_id uuid,
    input_schema jsonb NOT NULL,
    output_schema jsonb NOT NULL,
    vars_schema jsonb NOT NULL,
    expressions jsonb DEFAULT '[]'::jsonb NOT NULL,
    closure_version_ids uuid[] NOT NULL,
    closure_workflow_ids uuid[] NOT NULL,
    closure_node_refs text[] NOT NULL,
    closure_cel_profiles text[] NOT NULL,
    closure_depth integer NOT NULL,
    graph_hash character varying(64) NOT NULL,
    version_hash character varying(64) NOT NULL,
    published_by uuid,
    published_at timestamp with time zone DEFAULT now() NOT NULL,
    tainted_sites jsonb DEFAULT '[]'::jsonb NOT NULL,
    output_taint jsonb,
    open_scopes_cap integer,
    loop_depth integer
);

ALTER TABLE ONLY public.workflow_versions FORCE ROW LEVEL SECURITY;

--
-- Name: workflows; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.workflows (
    id uuid DEFAULT gen_random_uuid() NOT NULL,
    tenant_id uuid NOT NULL,
    name character varying(100) NOT NULL,
    enabled boolean DEFAULT true NOT NULL,
    active_version_id uuid,
    draft jsonb NOT NULL,
    draft_revision integer DEFAULT 1 NOT NULL,
    created_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    archived_at timestamp with time zone
);

ALTER TABLE ONLY public.workflows FORCE ROW LEVEL SECURITY;

--
-- Name: audit_anchors id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_anchors ALTER COLUMN id SET DEFAULT nextval('public.audit_anchors_id_seq'::regclass);

--
-- Name: audit_log seq; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log ALTER COLUMN seq SET DEFAULT nextval('public.audit_log_seq_seq'::regclass);

--
-- Name: current_build id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.current_build ALTER COLUMN id SET DEFAULT nextval('public.current_build_id_seq'::regclass);

--
-- Name: ingress_budget id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ingress_budget ALTER COLUMN id SET DEFAULT nextval('public.ingress_budget_id_seq'::regclass);

--
-- Name: run_duration_limits days; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_duration_limits ALTER COLUMN days SET DEFAULT nextval('public.run_duration_limits_days_seq'::regclass);

--
-- Name: audit_anchors audit_anchors_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_anchors
    ADD CONSTRAINT audit_anchors_pkey PRIMARY KEY (id);

--
-- Name: audit_anchors audit_anchors_scope_seq_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_anchors
    ADD CONSTRAINT audit_anchors_scope_seq_key UNIQUE (scope, seq);

--
-- Name: audit_checkpoints audit_checkpoints_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_checkpoints
    ADD CONSTRAINT audit_checkpoints_pkey PRIMARY KEY (scope, seq);

--
-- Name: audit_log audit_log_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_log
    ADD CONSTRAINT audit_log_pkey PRIMARY KEY (seq);

--
-- Name: auth_throttle auth_throttle_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.auth_throttle
    ADD CONSTRAINT auth_throttle_pkey PRIMARY KEY (kind, key);

--
-- Name: cel_profiles cel_profiles_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.cel_profiles
    ADD CONSTRAINT cel_profiles_pkey PRIMARY KEY (profile);

--
-- Name: claim_grants claim_grants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.claim_grants
    ADD CONSTRAINT claim_grants_pkey PRIMARY KEY (claim_id, run_id);

--
-- Name: connections connections_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connections
    ADD CONSTRAINT connections_pkey PRIMARY KEY (id);

--
-- Name: connections connections_tenant_id_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connections
    ADD CONSTRAINT connections_tenant_id_id UNIQUE (tenant_id, id);

--
-- Name: connections connections_tenant_id_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connections
    ADD CONSTRAINT connections_tenant_id_name_key UNIQUE (tenant_id, name);

--
-- Name: csv_mappings csv_mappings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_mappings
    ADD CONSTRAINT csv_mappings_pkey PRIMARY KEY (workflow_id);

--
-- Name: csv_uploads csv_uploads_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_uploads
    ADD CONSTRAINT csv_uploads_pkey PRIMARY KEY (id);

--
-- Name: current_build current_build_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.current_build
    ADD CONSTRAINT current_build_pkey PRIMARY KEY (id);

--
-- Name: data_keys data_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.data_keys
    ADD CONSTRAINT data_keys_pkey PRIMARY KEY (id);

--
-- Name: data_keys data_keys_tenant_id_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.data_keys
    ADD CONSTRAINT data_keys_tenant_id_version_key UNIQUE (tenant_id, version);

--
-- Name: dispatcher_reports dispatcher_reports_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatcher_reports
    ADD CONSTRAINT dispatcher_reports_pkey PRIMARY KEY (instance_id);

--
-- Name: draft_snapshots draft_snapshots_hash; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_hash UNIQUE (workflow_id, version_hash);

--
-- Name: draft_snapshots draft_snapshots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_pkey PRIMARY KEY (id);

--
-- Name: draft_snapshots draft_snapshots_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_tenant UNIQUE (id, workflow_id, tenant_id);

--
-- Name: egress_allowlist egress_allowlist_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.egress_allowlist
    ADD CONSTRAINT egress_allowlist_pkey PRIMARY KEY (id);

--
-- Name: inbound_events inbound_events_dedupe; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_events
    ADD CONSTRAINT inbound_events_dedupe UNIQUE (tenant_id, endpoint_id, dedupe_key);

--
-- Name: inbound_events inbound_events_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_events
    ADD CONSTRAINT inbound_events_pkey PRIMARY KEY (id);

--
-- Name: ingress_budget ingress_budget_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ingress_budget
    ADD CONSTRAINT ingress_budget_pkey PRIMARY KEY (id);

--
-- Name: ingress_outstanding ingress_outstanding_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ingress_outstanding
    ADD CONSTRAINT ingress_outstanding_pkey PRIMARY KEY (tenant_id);

--
-- Name: memberships memberships_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_pkey PRIMARY KEY (id);

--
-- Name: memberships memberships_tenant_id_user_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_tenant_id_user_id_key UNIQUE (tenant_id, user_id);

--
-- Name: node_type_versions node_type_versions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.node_type_versions
    ADD CONSTRAINT node_type_versions_pkey PRIMARY KEY (type, version);

--
-- Name: platform_keys platform_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platform_keys
    ADD CONSTRAINT platform_keys_pkey PRIMARY KEY (id);

--
-- Name: platform_keys platform_keys_version_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platform_keys
    ADD CONSTRAINT platform_keys_version_key UNIQUE (version);

--
-- Name: platform_settings platform_settings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.platform_settings
    ADD CONSTRAINT platform_settings_pkey PRIMARY KEY (id);

--
-- Name: plugin_calls plugin_calls_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plugin_calls
    ADD CONSTRAINT plugin_calls_pkey PRIMARY KEY (id);

--
-- Name: plugin_manifests plugin_manifests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plugin_manifests
    ADD CONSTRAINT plugin_manifests_pkey PRIMARY KEY (name);

--
-- Name: rate_buckets rate_buckets_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rate_buckets
    ADD CONSTRAINT rate_buckets_pkey PRIMARY KEY (tenant_id, scope);

--
-- Name: rate_scope_keys rate_scope_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rate_scope_keys
    ADD CONSTRAINT rate_scope_keys_pkey PRIMARY KEY (tenant_id);

--
-- Name: recovery_codes recovery_codes_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recovery_codes
    ADD CONSTRAINT recovery_codes_pkey PRIMARY KEY (id);

--
-- Name: retention_sweep_tenants retention_sweep_tenants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_sweep_tenants
    ADD CONSTRAINT retention_sweep_tenants_pkey PRIMARY KEY (sweep_id, tenant_id);

--
-- Name: retention_sweeps retention_sweeps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_sweeps
    ADD CONSTRAINT retention_sweeps_pkey PRIMARY KEY (id);

--
-- Name: run_duration_limits run_duration_limits_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_duration_limits
    ADD CONSTRAINT run_duration_limits_pkey PRIMARY KEY (days);

--
-- Name: run_inputs run_inputs_envelope_ref; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_inputs
    ADD CONSTRAINT run_inputs_envelope_ref UNIQUE (id, tenant_id, owner_run_id, role);

--
-- Name: run_inputs run_inputs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_inputs
    ADD CONSTRAINT run_inputs_pkey PRIMARY KEY (id);

--
-- Name: run_requests run_requests_idempotency; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_idempotency UNIQUE (tenant_id, idempotency_key);

--
-- Name: run_requests run_requests_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_pkey PRIMARY KEY (id);

--
-- Name: run_secret_index run_secret_index_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_secret_index
    ADD CONSTRAINT run_secret_index_pkey PRIMARY KEY (root_run_id);

--
-- Name: run_slots run_slots_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_slots
    ADD CONSTRAINT run_slots_pkey PRIMARY KEY (run_id);

--
-- Name: run_step_connections run_step_connections_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_step_connections
    ADD CONSTRAINT run_step_connections_pkey PRIMARY KEY (run_id, step_id, iteration_key, attempt, connection_id, revision);

--
-- Name: run_steps run_steps_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_steps
    ADD CONSTRAINT run_steps_pkey PRIMARY KEY (run_id, step_id, iteration_key, attempt);

--
-- Name: runs runs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (id);

--
-- Name: runs runs_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_tenant UNIQUE (id, tenant_id);

--
-- Name: schedule_incarnations schedule_incarnations_number; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_incarnations
    ADD CONSTRAINT schedule_incarnations_number UNIQUE (schedule_id, number);

--
-- Name: schedule_incarnations schedule_incarnations_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_incarnations
    ADD CONSTRAINT schedule_incarnations_pkey PRIMARY KEY (temporal_id);

--
-- Name: schedule_intervals schedule_intervals_one; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_intervals
    ADD CONSTRAINT schedule_intervals_one UNIQUE (temporal_id, kind);

--
-- Name: schedule_intervals schedule_intervals_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_intervals
    ADD CONSTRAINT schedule_intervals_pkey PRIMARY KEY (id);

--
-- Name: schedule_inventory_cutover schedule_inventory_cutover_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_inventory_cutover
    ADD CONSTRAINT schedule_inventory_cutover_pkey PRIMARY KEY (id);

--
-- Name: schedules schedules_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedules
    ADD CONSTRAINT schedules_pkey PRIMARY KEY (id);

--
-- Name: sessions sessions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_pkey PRIMARY KEY (id);

--
-- Name: sessions sessions_token_hash_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_token_hash_key UNIQUE (token_hash);

--
-- Name: step_outputs step_outputs_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.step_outputs
    ADD CONSTRAINT step_outputs_pkey PRIMARY KEY (id);

--
-- Name: tenant_event_counters tenant_event_counters_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_event_counters
    ADD CONSTRAINT tenant_event_counters_pkey PRIMARY KEY (tenant_id);

--
-- Name: tenant_event_keys tenant_event_keys_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_event_keys
    ADD CONSTRAINT tenant_event_keys_pkey PRIMARY KEY (tenant_id, version);

--
-- Name: tenant_retention tenant_retention_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_retention
    ADD CONSTRAINT tenant_retention_pkey PRIMARY KEY (tenant_id);

--
-- Name: tenant_run_limits tenant_run_limits_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_run_limits
    ADD CONSTRAINT tenant_run_limits_pkey PRIMARY KEY (tenant_id);

--
-- Name: tenants tenants_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_pkey PRIMARY KEY (id);

--
-- Name: tenants tenants_slug_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_slug_key UNIQUE (slug);

--
-- Name: tick_cutover tick_cutover_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tick_cutover
    ADD CONSTRAINT tick_cutover_pkey PRIMARY KEY (id);

--
-- Name: trigger_bindings trigger_bindings_one; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trigger_bindings
    ADD CONSTRAINT trigger_bindings_one UNIQUE (tenant_id, endpoint_id, workflow_id);

--
-- Name: trigger_bindings trigger_bindings_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trigger_bindings
    ADD CONSTRAINT trigger_bindings_pkey PRIMARY KEY (id);

--
-- Name: user_mfa user_mfa_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_mfa
    ADD CONSTRAINT user_mfa_pkey PRIMARY KEY (user_id);

--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

--
-- Name: webauthn_challenges webauthn_challenges_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_challenges
    ADD CONSTRAINT webauthn_challenges_pkey PRIMARY KEY (id);

--
-- Name: webauthn_credentials webauthn_credentials_credential_id_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_credentials
    ADD CONSTRAINT webauthn_credentials_credential_id_key UNIQUE (credential_id);

--
-- Name: webauthn_credentials webauthn_credentials_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_credentials
    ADD CONSTRAINT webauthn_credentials_pkey PRIMARY KEY (id);

--
-- Name: webhook_endpoints webhook_endpoints_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoints
    ADD CONSTRAINT webhook_endpoints_pkey PRIMARY KEY (id);

--
-- Name: webhook_endpoints webhook_endpoints_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoints
    ADD CONSTRAINT webhook_endpoints_tenant UNIQUE (id, tenant_id);

--
-- Name: work_failures work_failures_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.work_failures
    ADD CONSTRAINT work_failures_pkey PRIMARY KEY (tenant_id, item_id, kind);

--
-- Name: worker_instances worker_instances_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.worker_instances
    ADD CONSTRAINT worker_instances_pkey PRIMARY KEY (instance_id);

--
-- Name: workflow_versions workflow_versions_id_workflow; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_id_workflow UNIQUE (id, workflow_id);

--
-- Name: workflow_versions workflow_versions_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_pkey PRIMARY KEY (id);

--
-- Name: workflow_versions workflow_versions_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_tenant UNIQUE (id, workflow_id, tenant_id);

--
-- Name: workflow_versions workflow_versions_workflow_id_number_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_workflow_id_number_key UNIQUE (workflow_id, number);

--
-- Name: workflows workflows_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_pkey PRIMARY KEY (id);

--
-- Name: workflows workflows_tenant; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_tenant UNIQUE (id, tenant_id);

--
-- Name: workflows workflows_tenant_id_name_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_tenant_id_name_key UNIQUE (tenant_id, name);

--
-- Name: inbound_events_pending; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX inbound_events_pending ON public.inbound_events USING btree (tenant_id, received_at) WHERE ((status)::text = 'pending'::text);

--
-- Name: ix_audit_scope_seq; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_scope_seq ON public.audit_log USING btree (scope, seq DESC);

--
-- Name: ix_audit_tenant_seq; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_tenant_seq ON public.audit_log USING btree (tenant_id, seq DESC);

--
-- Name: ix_auth_throttle_window; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_auth_throttle_window ON public.auth_throttle USING btree (window_start);

--
-- Name: ix_claim_grants_tree; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_claim_grants_tree ON public.claim_grants USING btree (tenant_id, root_run_id);

--
-- Name: ix_memberships_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_memberships_user ON public.memberships USING btree (user_id);

--
-- Name: ix_run_inputs_tree; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_run_inputs_tree ON public.run_inputs USING btree (tenant_id, root_run_id);

--
-- Name: ix_sessions_user; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_sessions_user ON public.sessions USING btree (user_id);

--
-- Name: ix_step_outputs_tree; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_step_outputs_tree ON public.step_outputs USING btree (tenant_id, root_run_id);

--
-- Name: ix_users_email_lower; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ix_users_email_lower ON public.users USING btree (lower((email)::text));

--
-- Name: ix_webauthn_challenges_expires; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_webauthn_challenges_expires ON public.webauthn_challenges USING btree (expires_at);

--
-- Name: ix_worker_instances_build_checked; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_worker_instances_build_checked ON public.worker_instances USING btree (build_id, checked_at);

--
-- Name: ix_workflow_versions_closure_cel_profiles; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_workflow_versions_closure_cel_profiles ON public.workflow_versions USING gin (closure_cel_profiles);

--
-- Name: ix_workflow_versions_closure_node_refs; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_workflow_versions_closure_node_refs ON public.workflow_versions USING gin (closure_node_refs);

--
-- Name: plugin_calls_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX plugin_calls_due ON public.plugin_calls USING btree (created_at) WHERE ((state)::text = ANY (ARRAY[('pending'::character varying)::text, ('claimed'::character varying)::text]));

--
-- Name: run_inputs_one_csv; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX run_inputs_one_csv ON public.run_inputs USING btree (owner_run_id) WHERE ((role)::text = 'csv'::text);

--
-- Name: run_inputs_one_envelope; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX run_inputs_one_envelope ON public.run_inputs USING btree (owner_run_id) WHERE ((role)::text = 'envelope'::text);

--
-- Name: run_inputs_one_names; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX run_inputs_one_names ON public.run_inputs USING btree (owner_run_id) WHERE ((role)::text = 'names'::text);

--
-- Name: run_requests_draft_snapshot; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_requests_draft_snapshot ON public.run_requests USING btree (draft_snapshot_id) WHERE (draft_snapshot_id IS NOT NULL);

--
-- Name: run_requests_drafts; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_requests_drafts ON public.run_requests USING btree (tenant_id, workflow_id, actor_id, queued_at DESC, id DESC) WHERE (draft_snapshot_id IS NOT NULL);

--
-- Name: run_requests_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_requests_due ON public.run_requests USING btree (tenant_id, queued_at, id) WHERE ((status)::text = 'queued'::text);

--
-- Name: run_requests_listed; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_requests_listed ON public.run_requests USING btree (tenant_id, queued_at DESC, id DESC);

--
-- Name: run_requests_starting; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_requests_starting ON public.run_requests USING btree (starting_at) WHERE ((status)::text = 'starting'::text);

--
-- Name: run_slots_tenant; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX run_slots_tenant ON public.run_slots USING btree (tenant_id);

--
-- Name: runs_children; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_children ON public.runs USING btree (parent_run_id) WHERE (parent_run_id IS NOT NULL);

--
-- Name: runs_draft_snapshot; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_draft_snapshot ON public.runs USING btree (draft_snapshot_id) WHERE (draft_snapshot_id IS NOT NULL);

--
-- Name: runs_open; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_open ON public.runs USING btree (workflow_version_id) WHERE ((status)::text = 'running'::text);

--
-- Name: runs_open_subruns; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_open_subruns ON public.runs USING btree (next_check_at, id) WHERE (((status)::text = 'running'::text) AND (parent_run_id IS NOT NULL));

--
-- Name: runs_tenant_queued; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_tenant_queued ON public.runs USING btree (tenant_id, queued_at DESC, id DESC);

--
-- Name: runs_tree; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_tree ON public.runs USING btree (tenant_id, root_run_id);

--
-- Name: runs_workflow_ended; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_workflow_ended ON public.runs USING btree (workflow_id, ended_at DESC, id DESC) WHERE (ended_at IS NOT NULL);

--
-- Name: runs_workflow_last; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_workflow_last ON public.runs USING btree (workflow_id, mode, queued_at DESC, id DESC) WHERE ((kind)::text = 'run'::text);

--
-- Name: runs_workflow_last_published; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX runs_workflow_last_published ON public.runs USING btree (workflow_id, mode, queued_at DESC, id DESC) WHERE (((kind)::text = 'run'::text) AND (draft_snapshot_id IS NULL));

--
-- Name: schedule_incarnations_misses_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX schedule_incarnations_misses_due ON public.schedule_incarnations USING btree (misses_tried_at NULLS FIRST, temporal_id) WHERE ((retired_at IS NULL) AND (backfilled OR (unpause_sent_at IS NOT NULL) OR (landed_paused IS FALSE)));

--
-- Name: schedule_intervals_schedule; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX schedule_intervals_schedule ON public.schedule_intervals USING btree (schedule_id, starts_at);

--
-- Name: schedules_unsynced; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX schedules_unsynced ON public.schedules USING btree (updated_at, id) WHERE (generation > synced_generation);

--
-- Name: schedules_unsynced_visited; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX schedules_unsynced_visited ON public.schedules USING btree (sync_visited_at NULLS FIRST, updated_at, id) WHERE (generation > synced_generation);

--
-- Name: schedules_workflow; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX schedules_workflow ON public.schedules USING btree (tenant_id, workflow_id);

--
-- Name: ux_data_keys_active; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ux_data_keys_active ON public.data_keys USING btree (tenant_id) WHERE active;

--
-- Name: ux_platform_keys_active; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX ux_platform_keys_active ON public.platform_keys USING btree ((true)) WHERE active;

--
-- Name: audit_log audit_no_truncate; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_no_truncate BEFORE TRUNCATE ON public.audit_log FOR EACH STATEMENT EXECUTE FUNCTION public.audit_reject();

--
-- Name: audit_log audit_no_update; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER audit_no_update BEFORE DELETE OR UPDATE ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.audit_reject();

--
-- Name: draft_snapshots draft_snapshots_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER draft_snapshots_immutable BEFORE UPDATE ON public.draft_snapshots FOR EACH ROW EXECUTE FUNCTION public.draft_snapshots_immutable();

--
-- Name: inbound_events inbound_events_credit_deleted; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER inbound_events_credit_deleted AFTER DELETE ON public.inbound_events DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (((old.status)::text = 'pending'::text)) EXECUTE FUNCTION public.ingress_event_settled();

--
-- Name: inbound_events inbound_events_credit_settled; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER inbound_events_credit_settled AFTER UPDATE OF status ON public.inbound_events DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((((old.status)::text = 'pending'::text) AND ((new.status)::text <> 'pending'::text))) EXECUTE FUNCTION public.ingress_event_settled();

--
-- Name: ingress_budget ingress_budget_bounded; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER ingress_budget_bounded AFTER UPDATE OF outstanding ON public.ingress_budget DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((new.outstanding > old.outstanding)) EXECUTE FUNCTION public.ingress_budget_bounded();

--
-- Name: platform_settings platform_settings_recorded_once; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER platform_settings_recorded_once BEFORE DELETE OR UPDATE ON public.platform_settings FOR EACH ROW EXECUTE FUNCTION public.platform_settings_recorded_once();

--
-- Name: run_requests run_requests_credit_deleted; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER run_requests_credit_deleted AFTER DELETE ON public.run_requests DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((((old.source)::text = 'webhook'::text) AND ((old.status)::text = ANY (ARRAY[('queued'::character varying)::text, ('starting'::character varying)::text])))) EXECUTE FUNCTION public.ingress_request_settled();

--
-- Name: run_requests run_requests_credit_queued; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER run_requests_credit_queued AFTER INSERT ON public.run_requests DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((((new.source)::text = 'webhook'::text) AND ((new.status)::text = ANY (ARRAY[('queued'::character varying)::text, ('starting'::character varying)::text])))) EXECUTE FUNCTION public.ingress_request_queued();

--
-- Name: run_requests run_requests_credit_settled; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER run_requests_credit_settled AFTER UPDATE OF status ON public.run_requests DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN ((((old.source)::text = 'webhook'::text) AND ((old.status)::text = ANY (ARRAY[('queued'::character varying)::text, ('starting'::character varying)::text])) AND ((new.status)::text <> ALL (ARRAY[('queued'::character varying)::text, ('starting'::character varying)::text])))) EXECUTE FUNCTION public.ingress_request_settled();

--
-- Name: runs runs_root; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER runs_root BEFORE INSERT ON public.runs FOR EACH ROW EXECUTE FUNCTION public.runs_set_root();

--
-- Name: runs runs_tree; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER runs_tree BEFORE UPDATE OF root_run_id, parent_run_id ON public.runs FOR EACH ROW EXECUTE FUNCTION public.runs_tree_fixed();

--
-- Name: schedules schedules_inventoried; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER schedules_inventoried AFTER INSERT ON public.schedules FOR EACH ROW EXECUTE FUNCTION public.schedule_inventoried();

--
-- Name: tenant_event_counters tenant_event_counters_credit_gone; Type: TRIGGER; Schema: public; Owner: -
--

CREATE CONSTRAINT TRIGGER tenant_event_counters_credit_gone AFTER DELETE ON public.tenant_event_counters DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.ingress_tenant_gone();

--
-- Name: workflow_versions workflow_versions_immutable; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER workflow_versions_immutable BEFORE DELETE OR UPDATE ON public.workflow_versions FOR EACH ROW EXECUTE FUNCTION public.workflow_versions_immutable();

--
-- Name: claim_grants claim_grants_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.claim_grants
    ADD CONSTRAINT claim_grants_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: connections connections_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connections
    ADD CONSTRAINT connections_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE SET NULL;

--
-- Name: connections connections_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.connections
    ADD CONSTRAINT connections_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: csv_mappings csv_mappings_saved_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_mappings
    ADD CONSTRAINT csv_mappings_saved_by_fkey FOREIGN KEY (saved_by) REFERENCES public.users(id);

--
-- Name: csv_mappings csv_mappings_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_mappings
    ADD CONSTRAINT csv_mappings_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: csv_mappings csv_mappings_version; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_mappings
    ADD CONSTRAINT csv_mappings_version FOREIGN KEY (saved_against, workflow_id, tenant_id) REFERENCES public.workflow_versions(id, workflow_id, tenant_id);

--
-- Name: csv_mappings csv_mappings_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_mappings
    ADD CONSTRAINT csv_mappings_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: csv_uploads csv_uploads_owner_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_uploads
    ADD CONSTRAINT csv_uploads_owner_id_fkey FOREIGN KEY (owner_id) REFERENCES public.users(id);

--
-- Name: csv_uploads csv_uploads_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_uploads
    ADD CONSTRAINT csv_uploads_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: csv_uploads csv_uploads_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.csv_uploads
    ADD CONSTRAINT csv_uploads_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: draft_snapshots draft_snapshots_cel_profile_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_cel_profile_fkey FOREIGN KEY (cel_profile) REFERENCES public.cel_profiles(profile);

--
-- Name: draft_snapshots draft_snapshots_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: draft_snapshots draft_snapshots_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.draft_snapshots
    ADD CONSTRAINT draft_snapshots_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: egress_allowlist egress_allowlist_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.egress_allowlist
    ADD CONSTRAINT egress_allowlist_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: inbound_events inbound_events_endpoint; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.inbound_events
    ADD CONSTRAINT inbound_events_endpoint FOREIGN KEY (endpoint_id, tenant_id) REFERENCES public.webhook_endpoints(id, tenant_id);

--
-- Name: memberships memberships_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: memberships memberships_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: node_type_versions node_type_versions_plugin_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.node_type_versions
    ADD CONSTRAINT node_type_versions_plugin_fkey FOREIGN KEY (plugin) REFERENCES public.plugin_manifests(name);

--
-- Name: plugin_calls plugin_calls_tenant_id_connection_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plugin_calls
    ADD CONSTRAINT plugin_calls_tenant_id_connection_id_fkey FOREIGN KEY (tenant_id, connection_id) REFERENCES public.connections(tenant_id, id) ON DELETE CASCADE;

--
-- Name: plugin_calls plugin_calls_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.plugin_calls
    ADD CONSTRAINT plugin_calls_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: rate_buckets rate_buckets_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rate_buckets
    ADD CONSTRAINT rate_buckets_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: rate_scope_keys rate_scope_keys_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rate_scope_keys
    ADD CONSTRAINT rate_scope_keys_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: recovery_codes recovery_codes_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.recovery_codes
    ADD CONSTRAINT recovery_codes_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: retention_sweep_tenants retention_sweep_tenants_sweep_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.retention_sweep_tenants
    ADD CONSTRAINT retention_sweep_tenants_sweep_id_fkey FOREIGN KEY (sweep_id) REFERENCES public.retention_sweeps(id) ON DELETE CASCADE;

--
-- Name: run_inputs run_inputs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_inputs
    ADD CONSTRAINT run_inputs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: run_requests run_requests_draft; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_draft FOREIGN KEY (draft_snapshot_id, workflow_id, tenant_id) REFERENCES public.draft_snapshots(id, workflow_id, tenant_id);

--
-- Name: run_requests run_requests_envelope; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_envelope FOREIGN KEY (envelope_id, tenant_id, id, envelope_role) REFERENCES public.run_inputs(id, tenant_id, owner_run_id, role) ON DELETE RESTRICT;

--
-- Name: run_requests run_requests_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: run_requests run_requests_version; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_version FOREIGN KEY (workflow_version_id, workflow_id, tenant_id) REFERENCES public.workflow_versions(id, workflow_id, tenant_id);

--
-- Name: run_requests run_requests_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_requests
    ADD CONSTRAINT run_requests_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: run_secret_index run_secret_index_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_secret_index
    ADD CONSTRAINT run_secret_index_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: run_slots run_slots_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_slots
    ADD CONSTRAINT run_slots_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: run_step_connections run_step_connections_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_step_connections
    ADD CONSTRAINT run_step_connections_run FOREIGN KEY (run_id, tenant_id) REFERENCES public.runs(id, tenant_id) ON DELETE CASCADE;

--
-- Name: run_step_connections run_step_connections_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_step_connections
    ADD CONSTRAINT run_step_connections_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: run_steps run_steps_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_steps
    ADD CONSTRAINT run_steps_run FOREIGN KEY (run_id, tenant_id) REFERENCES public.runs(id, tenant_id) ON DELETE CASCADE;

--
-- Name: run_steps run_steps_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.run_steps
    ADD CONSTRAINT run_steps_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: runs runs_draft_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_draft_fk FOREIGN KEY (draft_snapshot_id, workflow_id, tenant_id) REFERENCES public.draft_snapshots(id, workflow_id, tenant_id);

--
-- Name: runs runs_parent_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_parent_run FOREIGN KEY (parent_run_id, tenant_id) REFERENCES public.runs(id, tenant_id);

--
-- Name: runs runs_root_run; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_root_run FOREIGN KEY (root_run_id, tenant_id) REFERENCES public.runs(id, tenant_id);

--
-- Name: runs runs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: runs runs_version_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_version_fk FOREIGN KEY (workflow_version_id, workflow_id, tenant_id) REFERENCES public.workflow_versions(id, workflow_id, tenant_id);

--
-- Name: schedule_incarnations schedule_incarnations_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_incarnations
    ADD CONSTRAINT schedule_incarnations_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: schedule_intervals schedule_intervals_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedule_intervals
    ADD CONSTRAINT schedule_intervals_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: schedules schedules_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedules
    ADD CONSTRAINT schedules_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id);

--
-- Name: schedules schedules_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedules
    ADD CONSTRAINT schedules_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: schedules schedules_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.schedules
    ADD CONSTRAINT schedules_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: sessions sessions_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.sessions
    ADD CONSTRAINT sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: step_outputs step_outputs_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.step_outputs
    ADD CONSTRAINT step_outputs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: tenant_event_counters tenant_event_counters_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_event_counters
    ADD CONSTRAINT tenant_event_counters_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: tenant_event_keys tenant_event_keys_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_event_keys
    ADD CONSTRAINT tenant_event_keys_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: tenant_retention tenant_retention_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_retention
    ADD CONSTRAINT tenant_retention_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: tenant_retention tenant_retention_updated_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_retention
    ADD CONSTRAINT tenant_retention_updated_by_fkey FOREIGN KEY (updated_by) REFERENCES public.users(id);

--
-- Name: tenant_run_limits tenant_run_limits_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.tenant_run_limits
    ADD CONSTRAINT tenant_run_limits_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: trigger_bindings trigger_bindings_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trigger_bindings
    ADD CONSTRAINT trigger_bindings_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id);

--
-- Name: trigger_bindings trigger_bindings_endpoint; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trigger_bindings
    ADD CONSTRAINT trigger_bindings_endpoint FOREIGN KEY (endpoint_id, tenant_id) REFERENCES public.webhook_endpoints(id, tenant_id);

--
-- Name: trigger_bindings trigger_bindings_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.trigger_bindings
    ADD CONSTRAINT trigger_bindings_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: user_mfa user_mfa_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.user_mfa
    ADD CONSTRAINT user_mfa_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: webauthn_challenges webauthn_challenges_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_challenges
    ADD CONSTRAINT webauthn_challenges_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: webauthn_credentials webauthn_credentials_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webauthn_credentials
    ADD CONSTRAINT webauthn_credentials_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;

--
-- Name: webhook_endpoints webhook_endpoints_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoints
    ADD CONSTRAINT webhook_endpoints_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id);

--
-- Name: webhook_endpoints webhook_endpoints_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.webhook_endpoints
    ADD CONSTRAINT webhook_endpoints_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: work_failures work_failures_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.work_failures
    ADD CONSTRAINT work_failures_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: workflow_versions workflow_versions_cel_profile_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_cel_profile_fkey FOREIGN KEY (cel_profile) REFERENCES public.cel_profiles(profile);

--
-- Name: workflow_versions workflow_versions_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);

--
-- Name: workflow_versions workflow_versions_workflow; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflow_versions
    ADD CONSTRAINT workflow_versions_workflow FOREIGN KEY (workflow_id, tenant_id) REFERENCES public.workflows(id, tenant_id);

--
-- Name: workflows workflows_active_version_fk; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_active_version_fk FOREIGN KEY (active_version_id, id, tenant_id) REFERENCES public.workflow_versions(id, workflow_id, tenant_id);

--
-- Name: workflows workflows_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id) ON DELETE SET NULL;

--
-- Name: workflows workflows_tenant_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.workflows
    ADD CONSTRAINT workflows_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id) ON DELETE CASCADE;

--
-- Name: audit_log audit_auditor_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY audit_auditor_read ON public.audit_log FOR SELECT TO dewpoint_auditor USING (true);

--
-- Name: audit_checkpoints; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.audit_checkpoints ENABLE ROW LEVEL SECURITY;

--
-- Name: audit_checkpoints audit_checkpoints_auditor; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY audit_checkpoints_auditor ON public.audit_checkpoints TO dewpoint_auditor USING (true) WITH CHECK (true);

--
-- Name: audit_checkpoints audit_checkpoints_tenant_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY audit_checkpoints_tenant_read ON public.audit_checkpoints FOR SELECT USING ((scope = (public.app_tenant_id())::text));

--
-- Name: audit_log; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.audit_log ENABLE ROW LEVEL SECURITY;

--
-- Name: audit_log audit_tenant_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY audit_tenant_read ON public.audit_log FOR SELECT USING ((tenant_id = public.app_tenant_id()));

--
-- Name: claim_grants; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.claim_grants ENABLE ROW LEVEL SECURITY;

--
-- Name: claim_grants claim_grants_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY claim_grants_scope ON public.claim_grants USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: connections; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.connections ENABLE ROW LEVEL SECURITY;

--
-- Name: connections connections_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY connections_scope ON public.connections USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: csv_mappings; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.csv_mappings ENABLE ROW LEVEL SECURITY;

--
-- Name: csv_mappings csv_mappings_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY csv_mappings_key_admin ON public.csv_mappings TO dewpoint_admin USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: csv_mappings csv_mappings_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY csv_mappings_scope ON public.csv_mappings TO dewpoint_api USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: csv_uploads; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.csv_uploads ENABLE ROW LEVEL SECURITY;

--
-- Name: csv_uploads csv_uploads_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY csv_uploads_key_admin ON public.csv_uploads TO dewpoint_admin USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: csv_uploads csv_uploads_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY csv_uploads_retention ON public.csv_uploads TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: csv_uploads csv_uploads_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY csv_uploads_scope ON public.csv_uploads TO dewpoint_api USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: data_keys; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.data_keys ENABLE ROW LEVEL SECURITY;

--
-- Name: data_keys data_keys_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY data_keys_key_admin ON public.data_keys TO dewpoint_admin USING (true) WITH CHECK (true);

--
-- Name: data_keys data_keys_tenant; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY data_keys_tenant ON public.data_keys USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: draft_snapshots; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.draft_snapshots ENABLE ROW LEVEL SECURITY;

--
-- Name: draft_snapshots draft_snapshots_platform_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY draft_snapshots_platform_read ON public.draft_snapshots FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: draft_snapshots draft_snapshots_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY draft_snapshots_scope ON public.draft_snapshots USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: egress_allowlist; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.egress_allowlist ENABLE ROW LEVEL SECURITY;

--
-- Name: egress_allowlist egress_allowlist_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY egress_allowlist_admin ON public.egress_allowlist TO dewpoint_admin USING (true) WITH CHECK (true);

--
-- Name: egress_allowlist egress_allowlist_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY egress_allowlist_scope ON public.egress_allowlist FOR SELECT TO dewpoint_api, dewpoint_worker USING (((tenant_id IS NULL) OR (tenant_id = public.app_tenant_id())));

--
-- Name: inbound_events; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.inbound_events ENABLE ROW LEVEL SECURITY;

--
-- Name: inbound_events inbound_events_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY inbound_events_key_admin ON public.inbound_events TO dewpoint_admin USING ((tenant_id = public.app_tenant_id()));

--
-- Name: inbound_events inbound_events_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY inbound_events_retention ON public.inbound_events TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: inbound_events inbound_events_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY inbound_events_scope ON public.inbound_events TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: ingress_outstanding; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.ingress_outstanding ENABLE ROW LEVEL SECURITY;

--
-- Name: memberships; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;

--
-- Name: memberships memberships_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY memberships_scope ON public.memberships USING (((tenant_id = public.app_tenant_id()) OR (user_id = public.app_user_id()))) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: plugin_calls; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.plugin_calls ENABLE ROW LEVEL SECURITY;

--
-- Name: plugin_calls plugin_calls_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY plugin_calls_key_admin ON public.plugin_calls TO dewpoint_admin USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: plugin_calls plugin_calls_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY plugin_calls_scope ON public.plugin_calls TO dewpoint_api, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: rate_buckets; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.rate_buckets ENABLE ROW LEVEL SECURITY;

--
-- Name: rate_buckets rate_buckets_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY rate_buckets_scope ON public.rate_buckets TO dewpoint_api, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: rate_scope_keys; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.rate_scope_keys ENABLE ROW LEVEL SECURITY;

--
-- Name: rate_scope_keys rate_scope_keys_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY rate_scope_keys_key_admin ON public.rate_scope_keys TO dewpoint_admin USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: rate_scope_keys rate_scope_keys_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY rate_scope_keys_scope ON public.rate_scope_keys TO dewpoint_api, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: retention_sweep_tenants; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.retention_sweep_tenants ENABLE ROW LEVEL SECURITY;

--
-- Name: retention_sweep_tenants retention_sweep_tenants_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY retention_sweep_tenants_scope ON public.retention_sweep_tenants TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_inputs; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_inputs ENABLE ROW LEVEL SECURITY;

--
-- Name: run_inputs run_inputs_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_inputs_scope ON public.run_inputs USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_requests; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_requests ENABLE ROW LEVEL SECURITY;

--
-- Name: run_requests run_requests_platform_cancel; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_requests_platform_cancel ON public.run_requests FOR UPDATE TO dewpoint_admin USING (((status)::text = 'queued'::text)) WITH CHECK (((status)::text = 'cancelled'::text));

--
-- Name: run_requests run_requests_platform_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_requests_platform_read ON public.run_requests FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: run_requests run_requests_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_requests_retention ON public.run_requests TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_requests run_requests_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_requests_scope ON public.run_requests TO dewpoint_api, dewpoint_dispatch, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_secret_index; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_secret_index ENABLE ROW LEVEL SECURITY;

--
-- Name: run_secret_index run_secret_index_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_secret_index_scope ON public.run_secret_index USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_slots; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_slots ENABLE ROW LEVEL SECURITY;

--
-- Name: run_slots run_slots_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_slots_scope ON public.run_slots TO dewpoint_api, dewpoint_dispatch, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_step_connections; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_step_connections ENABLE ROW LEVEL SECURITY;

--
-- Name: run_step_connections run_step_connections_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_step_connections_scope ON public.run_step_connections USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: run_steps; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.run_steps ENABLE ROW LEVEL SECURITY;

--
-- Name: run_steps run_steps_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY run_steps_scope ON public.run_steps USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: runs; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.runs ENABLE ROW LEVEL SECURITY;

--
-- Name: runs runs_platform_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY runs_platform_read ON public.runs FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: runs runs_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY runs_scope ON public.runs USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: schedule_incarnations; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.schedule_incarnations ENABLE ROW LEVEL SECURITY;

--
-- Name: schedule_incarnations schedule_incarnations_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY schedule_incarnations_scope ON public.schedule_incarnations TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: schedule_intervals; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.schedule_intervals ENABLE ROW LEVEL SECURITY;

--
-- Name: schedule_intervals schedule_intervals_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY schedule_intervals_scope ON public.schedule_intervals TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: schedules; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.schedules ENABLE ROW LEVEL SECURITY;

--
-- Name: schedules schedules_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY schedules_key_admin ON public.schedules TO dewpoint_admin USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: schedules schedules_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY schedules_retention ON public.schedules TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: schedules schedules_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY schedules_scope ON public.schedules TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: step_outputs; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.step_outputs ENABLE ROW LEVEL SECURITY;

--
-- Name: step_outputs step_outputs_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY step_outputs_scope ON public.step_outputs USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_event_counters; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.tenant_event_counters ENABLE ROW LEVEL SECURITY;

--
-- Name: tenant_event_counters tenant_event_counters_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_event_counters_retention ON public.tenant_event_counters TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_event_counters tenant_event_counters_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_event_counters_scope ON public.tenant_event_counters TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_event_keys; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.tenant_event_keys ENABLE ROW LEVEL SECURITY;

--
-- Name: tenant_event_keys tenant_event_keys_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_event_keys_key_admin ON public.tenant_event_keys TO dewpoint_admin USING (true) WITH CHECK (true);

--
-- Name: tenant_event_keys tenant_event_keys_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_event_keys_scope ON public.tenant_event_keys TO dewpoint_admin, dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_retention; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.tenant_retention ENABLE ROW LEVEL SECURITY;

--
-- Name: tenant_retention tenant_retention_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_retention_retention ON public.tenant_retention TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_retention tenant_retention_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_retention_scope ON public.tenant_retention TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenant_run_limits; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.tenant_run_limits ENABLE ROW LEVEL SECURITY;

--
-- Name: tenant_run_limits tenant_run_limits_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenant_run_limits_scope ON public.tenant_run_limits TO dewpoint_api, dewpoint_dispatch, dewpoint_worker USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: tenants; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY;

--
-- Name: tenants tenants_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenants_key_admin ON public.tenants FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: tenants tenants_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenants_retention ON public.tenants FOR SELECT TO dewpoint_retention USING (true);

--
-- Name: tenants tenants_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY tenants_scope ON public.tenants USING (((id = public.app_tenant_id()) OR (EXISTS ( SELECT 1
   FROM public.memberships m
  WHERE ((m.tenant_id = tenants.id) AND (m.user_id = public.app_user_id())))))) WITH CHECK ((id = public.app_tenant_id()));

--
-- Name: trigger_bindings; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.trigger_bindings ENABLE ROW LEVEL SECURITY;

--
-- Name: trigger_bindings trigger_bindings_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY trigger_bindings_scope ON public.trigger_bindings TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: webhook_endpoints; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.webhook_endpoints ENABLE ROW LEVEL SECURITY;

--
-- Name: webhook_endpoints webhook_endpoints_key_admin; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY webhook_endpoints_key_admin ON public.webhook_endpoints TO dewpoint_admin USING (true) WITH CHECK (true);

--
-- Name: webhook_endpoints webhook_endpoints_retention; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY webhook_endpoints_retention ON public.webhook_endpoints TO dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: webhook_endpoints webhook_endpoints_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY webhook_endpoints_scope ON public.webhook_endpoints TO dewpoint_api, dewpoint_dispatch USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: work_failures; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.work_failures ENABLE ROW LEVEL SECURITY;

--
-- Name: work_failures work_failures_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY work_failures_scope ON public.work_failures TO dewpoint_dispatch, dewpoint_retention USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: workflow_versions; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.workflow_versions ENABLE ROW LEVEL SECURITY;

--
-- Name: workflow_versions workflow_versions_platform_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY workflow_versions_platform_read ON public.workflow_versions FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: workflow_versions workflow_versions_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY workflow_versions_scope ON public.workflow_versions USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: workflows; Type: ROW SECURITY; Schema: public; Owner: -
--

ALTER TABLE public.workflows ENABLE ROW LEVEL SECURITY;

--
-- Name: workflows workflows_platform_read; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY workflows_platform_read ON public.workflows FOR SELECT TO dewpoint_admin USING (true);

--
-- Name: workflows workflows_scope; Type: POLICY; Schema: public; Owner: -
--

CREATE POLICY workflows_scope ON public.workflows USING ((tenant_id = public.app_tenant_id())) WITH CHECK ((tenant_id = public.app_tenant_id()));

--
-- Name: SCHEMA public; Type: ACL; Schema: -; Owner: -
--

REVOKE USAGE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO dewpoint_api;
GRANT USAGE ON SCHEMA public TO dewpoint_ingress;
GRANT USAGE ON SCHEMA public TO dewpoint_dispatch;
GRANT USAGE ON SCHEMA public TO dewpoint_worker;
GRANT USAGE ON SCHEMA public TO dewpoint_admin;
GRANT USAGE ON SCHEMA public TO dewpoint_auditor;
GRANT USAGE ON SCHEMA public TO dewpoint_retention;

--
-- Name: LANGUAGE plpgsql; Type: ACL; Schema: -; Owner: -
--

REVOKE ALL ON LANGUAGE plpgsql FROM PUBLIC;

--
-- Name: FUNCTION app_tenant_id(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.app_tenant_id() FROM PUBLIC;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_admin;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_api;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_auditor;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_dispatch;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_retention;
GRANT ALL ON FUNCTION public.app_tenant_id() TO dewpoint_worker;

--
-- Name: FUNCTION app_user_id(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.app_user_id() FROM PUBLIC;
GRANT ALL ON FUNCTION public.app_user_id() TO dewpoint_admin;
GRANT ALL ON FUNCTION public.app_user_id() TO dewpoint_api;
GRANT ALL ON FUNCTION public.app_user_id() TO dewpoint_dispatch;
GRANT ALL ON FUNCTION public.app_user_id() TO dewpoint_retention;
GRANT ALL ON FUNCTION public.app_user_id() TO dewpoint_worker;

--
-- Name: FUNCTION armor(bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.armor(bytea) FROM PUBLIC;

--
-- Name: FUNCTION armor(bytea, text[], text[]); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.armor(bytea, text[], text[]) FROM PUBLIC;

--
-- Name: FUNCTION audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_api;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_worker;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_dispatch;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_ingress;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_admin;
GRANT ALL ON FUNCTION public.audit_append(p_tenant uuid, p_actor uuid, p_action text, p_target_type text, p_target_id text, p_details jsonb) TO dewpoint_retention;

--
-- Name: FUNCTION audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_admin;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_api;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_auditor;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_dispatch;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_ingress;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_retention;
GRANT ALL ON FUNCTION public.audit_canonical(p_seq bigint, p_scope text, p_actor uuid, p_action text, p_tt text, p_tid text, p_details jsonb, p_ts timestamp with time zone) TO dewpoint_worker;

--
-- Name: FUNCTION audit_prune(p_scope text, p_through bigint, p_older_than_days integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.audit_prune(p_scope text, p_through bigint, p_older_than_days integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.audit_prune(p_scope text, p_through bigint, p_older_than_days integer) TO dewpoint_auditor;

--
-- Name: FUNCTION audit_pruning_enabled(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.audit_pruning_enabled() FROM PUBLIC;
GRANT ALL ON FUNCTION public.audit_pruning_enabled() TO dewpoint_auditor;

--
-- Name: FUNCTION audit_reject(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.audit_reject() FROM PUBLIC;

--
-- Name: FUNCTION cancel_candidates(max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.cancel_candidates(max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cancel_candidates(max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION crypt(text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.crypt(text, text) FROM PUBLIC;

--
-- Name: FUNCTION dearmor(text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.dearmor(text) FROM PUBLIC;

--
-- Name: FUNCTION decrypt(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.decrypt(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION decrypt_iv(bytea, bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.decrypt_iv(bytea, bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION digest(bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.digest(bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION digest(text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.digest(text, text) FROM PUBLIC;

--
-- Name: FUNCTION disable_production_runs(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.disable_production_runs() FROM PUBLIC;
GRANT ALL ON FUNCTION public.disable_production_runs() TO dewpoint_admin;

--
-- Name: FUNCTION dispatch_candidates(max_tenants integer, after_queued_at timestamp with time zone, after_request uuid); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.dispatch_candidates(max_tenants integer, after_queued_at timestamp with time zone, after_request uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION public.dispatch_candidates(max_tenants integer, after_queued_at timestamp with time zone, after_request uuid) TO dewpoint_dispatch;

--
-- Name: FUNCTION dispatch_next(tenants uuid[]); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.dispatch_next(tenants uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION public.dispatch_next(tenants uuid[]) TO dewpoint_dispatch;

--
-- Name: FUNCTION draft_snapshots_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.draft_snapshots_immutable() FROM PUBLIC;

--
-- Name: FUNCTION encrypt(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.encrypt(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION encrypt_iv(bytea, bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.encrypt_iv(bytea, bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION end_unstarted_run(run uuid); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.end_unstarted_run(run uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION public.end_unstarted_run(run uuid) TO dewpoint_api;
GRANT ALL ON FUNCTION public.end_unstarted_run(run uuid) TO dewpoint_admin;
GRANT ALL ON FUNCTION public.end_unstarted_run(run uuid) TO dewpoint_retention;

--
-- Name: FUNCTION event_candidates(max_events integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.event_candidates(max_events integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.event_candidates(max_events integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION event_candidates(max_events integer, busy_endpoints uuid[], busy_tenants uuid[]); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.event_candidates(max_events integer, busy_endpoints uuid[], busy_tenants uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION public.event_candidates(max_events integer, busy_endpoints uuid[], busy_tenants uuid[]) TO dewpoint_dispatch;

--
-- Name: FUNCTION gen_random_bytes(integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.gen_random_bytes(integer) FROM PUBLIC;

--
-- Name: FUNCTION gen_random_uuid(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.gen_random_uuid() FROM PUBLIC;

--
-- Name: FUNCTION gen_salt(text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.gen_salt(text) FROM PUBLIC;

--
-- Name: FUNCTION gen_salt(text, integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.gen_salt(text, integer) FROM PUBLIC;

--
-- Name: FUNCTION hmac(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.hmac(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION hmac(text, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.hmac(text, text, text) FROM PUBLIC;

--
-- Name: FUNCTION incarnation_miss_candidates(max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.incarnation_miss_candidates(max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.incarnation_miss_candidates(max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION ingress_admit(p_tenant uuid, p_weight bigint, p_events integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_admit(p_tenant uuid, p_weight bigint, p_events integer) FROM PUBLIC;

--
-- Name: FUNCTION ingress_budget_bounded(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_budget_bounded() FROM PUBLIC;

--
-- Name: FUNCTION ingress_budget_drift(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_budget_drift() FROM PUBLIC;
GRANT ALL ON FUNCTION public.ingress_budget_drift() TO dewpoint_dispatch;

--
-- Name: FUNCTION ingress_credit(p_tenant uuid, p_delta bigint); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_credit(p_tenant uuid, p_delta bigint) FROM PUBLIC;

--
-- Name: FUNCTION ingress_environment(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_environment() FROM PUBLIC;
GRANT ALL ON FUNCTION public.ingress_environment() TO dewpoint_ingress;

--
-- Name: FUNCTION ingress_event_settled(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_event_settled() FROM PUBLIC;

--
-- Name: FUNCTION ingress_limit(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_limit() FROM PUBLIC;
GRANT ALL ON FUNCTION public.ingress_limit() TO dewpoint_api;

--
-- Name: FUNCTION ingress_matched(p_credit bigint, p_requests bigint); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_matched(p_credit bigint, p_requests bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION public.ingress_matched(p_credit bigint, p_requests bigint) TO dewpoint_dispatch;

--
-- Name: FUNCTION ingress_request_queued(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_request_queued() FROM PUBLIC;

--
-- Name: FUNCTION ingress_request_settled(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_request_settled() FROM PUBLIC;

--
-- Name: FUNCTION ingress_room(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_room() FROM PUBLIC;

--
-- Name: FUNCTION ingress_started(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_started() FROM PUBLIC;

--
-- Name: FUNCTION ingress_tenant_gone(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.ingress_tenant_gone() FROM PUBLIC;

--
-- Name: FUNCTION orphan_subruns(grace interval, max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.orphan_subruns(grace interval, max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.orphan_subruns(grace interval, max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION pgp_armor_headers(text, OUT key text, OUT value text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_armor_headers(text, OUT key text, OUT value text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_key_id(bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_key_id(bytea) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt(bytea, bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt(bytea, bytea) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt(bytea, bytea, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt(bytea, bytea, text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt_bytea(bytea, bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt_bytea(bytea, bytea) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt_bytea(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt_bytea(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_decrypt_bytea(bytea, bytea, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_decrypt_bytea(bytea, bytea, text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_encrypt(text, bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_encrypt(text, bytea) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_encrypt(text, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_encrypt(text, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_encrypt_bytea(bytea, bytea); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_encrypt_bytea(bytea, bytea) FROM PUBLIC;

--
-- Name: FUNCTION pgp_pub_encrypt_bytea(bytea, bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_pub_encrypt_bytea(bytea, bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_decrypt(bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_decrypt(bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_decrypt(bytea, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_decrypt(bytea, text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_decrypt_bytea(bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_decrypt_bytea(bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_decrypt_bytea(bytea, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_decrypt_bytea(bytea, text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_encrypt(text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_encrypt(text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_encrypt(text, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_encrypt(text, text, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_encrypt_bytea(bytea, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_encrypt_bytea(bytea, text) FROM PUBLIC;

--
-- Name: FUNCTION pgp_sym_encrypt_bytea(bytea, text, text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.pgp_sym_encrypt_bytea(bytea, text, text) FROM PUBLIC;

--
-- Name: FUNCTION platform_settings_recorded_once(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.platform_settings_recorded_once() FROM PUBLIC;

--
-- Name: FUNCTION plugin_call_candidates(refs text[], types text[], hashes text[], max_calls integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.plugin_call_candidates(refs text[], types text[], hashes text[], max_calls integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.plugin_call_candidates(refs text[], types text[], hashes text[], max_calls integer) TO dewpoint_worker;

--
-- Name: FUNCTION plugin_calls_sweep(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.plugin_calls_sweep() FROM PUBLIC;
GRANT ALL ON FUNCTION public.plugin_calls_sweep() TO dewpoint_worker;

--
-- Name: FUNCTION reconcile_candidates(grace interval, recheck interval, max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.reconcile_candidates(grace interval, recheck interval, max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.reconcile_candidates(grace interval, recheck interval, max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION record_inbound_events(p_endpoint uuid, p_refusal text, p_bytes_read bigint, p_ids uuid[], p_sealed bytea[], p_key_versions integer[], p_dedupe bytea[], p_digests bytea[]); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.record_inbound_events(p_endpoint uuid, p_refusal text, p_bytes_read bigint, p_ids uuid[], p_sealed bytea[], p_key_versions integer[], p_dedupe bytea[], p_digests bytea[]) FROM PUBLIC;
GRANT ALL ON FUNCTION public.record_inbound_events(p_endpoint uuid, p_refusal text, p_bytes_read bigint, p_ids uuid[], p_sealed bytea[], p_key_versions integer[], p_dedupe bytea[], p_digests bytea[]) TO dewpoint_ingress;

--
-- Name: FUNCTION recount_candidates(max_tenants integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.recount_candidates(max_tenants integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.recount_candidates(max_tenants integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION resolve_webhook_endpoint(p_endpoint uuid); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.resolve_webhook_endpoint(p_endpoint uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION public.resolve_webhook_endpoint(p_endpoint uuid) TO dewpoint_ingress;

--
-- Name: FUNCTION retention_sweep_summary(p_sweep bigint, OUT tenants bigint, OUT unaudited bigint, OUT failed boolean, OUT lag_s double precision); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.retention_sweep_summary(p_sweep bigint, OUT tenants bigint, OUT unaudited bigint, OUT failed boolean, OUT lag_s double precision) FROM PUBLIC;
GRANT ALL ON FUNCTION public.retention_sweep_summary(p_sweep bigint, OUT tenants bigint, OUT unaudited bigint, OUT failed boolean, OUT lag_s double precision) TO dewpoint_retention;

--
-- Name: FUNCTION retention_sweep_unaudited(p_sweep bigint); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.retention_sweep_unaudited(p_sweep bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION public.retention_sweep_unaudited(p_sweep bigint) TO dewpoint_retention;

--
-- Name: FUNCTION runs_set_root(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.runs_set_root() FROM PUBLIC;

--
-- Name: FUNCTION runs_tree_fixed(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.runs_tree_fixed() FROM PUBLIC;

--
-- Name: FUNCTION schedule_candidates(max_schedules integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_candidates(max_schedules integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.schedule_candidates(max_schedules integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION schedule_inventoried(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_inventoried() FROM PUBLIC;

--
-- Name: FUNCTION schedule_inventory_capture(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_inventory_capture() FROM PUBLIC;
GRANT ALL ON FUNCTION public.schedule_inventory_capture() TO dewpoint_admin;

--
-- Name: FUNCTION schedule_inventory_catch_up(after uuid, max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_inventory_catch_up(after uuid, max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.schedule_inventory_catch_up(after uuid, max_rows integer) TO dewpoint_admin;

--
-- Name: FUNCTION schedule_inventory_cutover_record(capture text); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_inventory_cutover_record(capture text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.schedule_inventory_cutover_record(capture text) TO dewpoint_admin;

--
-- Name: FUNCTION schedule_miss_candidates(max_schedules integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.schedule_miss_candidates(max_schedules integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.schedule_miss_candidates(max_schedules integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION set_ingress_capacity(patch jsonb); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.set_ingress_capacity(patch jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION public.set_ingress_capacity(patch jsonb) TO dewpoint_api;

--
-- Name: FUNCTION stray_incarnations(max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.stray_incarnations(max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.stray_incarnations(max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION work_failures_clear(names text[], tenants uuid[], items uuid[]); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.work_failures_clear(names text[], tenants uuid[], items uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION public.work_failures_clear(names text[], tenants uuid[], items uuid[]) TO dewpoint_dispatch;

--
-- Name: FUNCTION work_settled_clear(max_rows integer); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.work_settled_clear(max_rows integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.work_settled_clear(max_rows integer) TO dewpoint_dispatch;

--
-- Name: FUNCTION workflow_versions_immutable(); Type: ACL; Schema: public; Owner: -
--

REVOKE ALL ON FUNCTION public.workflow_versions_immutable() FROM PUBLIC;

--
-- Name: TABLE audit_anchors; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.audit_anchors TO dewpoint_auditor;

--
-- Name: SEQUENCE audit_anchors_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT USAGE ON SEQUENCE public.audit_anchors_id_seq TO dewpoint_auditor;

--
-- Name: TABLE audit_checkpoints; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.audit_checkpoints TO dewpoint_api;
GRANT SELECT ON TABLE public.audit_checkpoints TO dewpoint_admin;
GRANT SELECT,INSERT ON TABLE public.audit_checkpoints TO dewpoint_auditor;

--
-- Name: TABLE audit_log; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.audit_log TO dewpoint_api;
GRANT SELECT ON TABLE public.audit_log TO dewpoint_admin;
GRANT SELECT ON TABLE public.audit_log TO dewpoint_auditor;

--
-- Name: TABLE auth_throttle; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.auth_throttle TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.auth_throttle TO dewpoint_admin;

--
-- Name: TABLE cel_profiles; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.cel_profiles TO dewpoint_api;
GRANT SELECT ON TABLE public.cel_profiles TO dewpoint_worker;
GRANT SELECT ON TABLE public.cel_profiles TO dewpoint_dispatch;
GRANT SELECT,INSERT,UPDATE ON TABLE public.cel_profiles TO dewpoint_admin;

--
-- Name: TABLE claim_grants; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.claim_grants TO dewpoint_worker;
GRANT SELECT,DELETE ON TABLE public.claim_grants TO dewpoint_retention;

--
-- Name: TABLE connections; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.connections TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.connections TO dewpoint_admin;
GRANT SELECT ON TABLE public.connections TO dewpoint_worker;

--
-- Name: TABLE csv_mappings; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.csv_mappings TO dewpoint_api;
GRANT SELECT ON TABLE public.csv_mappings TO dewpoint_admin;

--
-- Name: COLUMN csv_mappings.mapping; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(mapping) ON TABLE public.csv_mappings TO dewpoint_admin;

--
-- Name: TABLE csv_uploads; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.csv_uploads TO dewpoint_api;
GRANT SELECT,DELETE ON TABLE public.csv_uploads TO dewpoint_retention;
GRANT SELECT ON TABLE public.csv_uploads TO dewpoint_admin;

--
-- Name: COLUMN csv_uploads.staged; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(staged) ON TABLE public.csv_uploads TO dewpoint_api;
GRANT UPDATE(staged) ON TABLE public.csv_uploads TO dewpoint_admin;

--
-- Name: COLUMN csv_uploads.consumed_by; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(consumed_by) ON TABLE public.csv_uploads TO dewpoint_api;

--
-- Name: COLUMN csv_uploads.consumed_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(consumed_at) ON TABLE public.csv_uploads TO dewpoint_api;

--
-- Name: TABLE current_build; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.current_build TO dewpoint_api;
GRANT SELECT,INSERT,UPDATE ON TABLE public.current_build TO dewpoint_dispatch;

--
-- Name: TABLE data_keys; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.data_keys TO dewpoint_api;
GRANT SELECT,INSERT,UPDATE ON TABLE public.data_keys TO dewpoint_worker;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.data_keys TO dewpoint_admin;
GRANT SELECT ON TABLE public.data_keys TO dewpoint_dispatch;

--
-- Name: TABLE dispatcher_reports; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.dispatcher_reports TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.dispatcher_reports TO dewpoint_admin;

--
-- Name: TABLE draft_snapshots; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.draft_snapshots TO dewpoint_api;
GRANT SELECT ON TABLE public.draft_snapshots TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.draft_snapshots TO dewpoint_worker;
GRANT SELECT ON TABLE public.draft_snapshots TO dewpoint_admin;
GRANT SELECT,DELETE ON TABLE public.draft_snapshots TO dewpoint_retention;

--
-- Name: TABLE egress_allowlist; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.egress_allowlist TO dewpoint_api;
GRANT SELECT ON TABLE public.egress_allowlist TO dewpoint_worker;
GRANT SELECT,INSERT,DELETE ON TABLE public.egress_allowlist TO dewpoint_admin;

--
-- Name: TABLE inbound_events; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT,DELETE ON TABLE public.inbound_events TO dewpoint_retention;

--
-- Name: COLUMN inbound_events.id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(id) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.tenant_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(tenant_id) ON TABLE public.inbound_events TO dewpoint_api;
GRANT SELECT(tenant_id) ON TABLE public.inbound_events TO dewpoint_admin;

--
-- Name: COLUMN inbound_events.endpoint_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(endpoint_id) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.dedupe_key; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(dedupe_key) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.content_digest; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(content_digest) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.key_version; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(key_version) ON TABLE public.inbound_events TO dewpoint_api;
GRANT SELECT(key_version) ON TABLE public.inbound_events TO dewpoint_admin;

--
-- Name: COLUMN inbound_events.size_bytes; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(size_bytes) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.status; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(status) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(status),UPDATE(status) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.reason; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(reason) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(reason),UPDATE(reason) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.attempts; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(attempts) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(attempts) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.next_attempt_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(next_attempt_at) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(next_attempt_at) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.request_count; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(request_count) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(request_count) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.received_at; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(received_at) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.ended_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ended_at) ON TABLE public.inbound_events TO dewpoint_dispatch;
GRANT SELECT(ended_at),UPDATE(ended_at) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: COLUMN inbound_events.credit; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(credit) ON TABLE public.inbound_events TO dewpoint_api;

--
-- Name: TABLE ingress_budget; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.ingress_budget TO dewpoint_api;
GRANT SELECT ON TABLE public.ingress_budget TO dewpoint_dispatch;

--
-- Name: TABLE memberships; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.memberships TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.memberships TO dewpoint_admin;
GRANT SELECT ON TABLE public.memberships TO dewpoint_worker;
GRANT SELECT ON TABLE public.memberships TO dewpoint_dispatch;

--
-- Name: TABLE node_type_versions; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.node_type_versions TO dewpoint_api;
GRANT SELECT ON TABLE public.node_type_versions TO dewpoint_worker;
GRANT SELECT ON TABLE public.node_type_versions TO dewpoint_dispatch;
GRANT SELECT,INSERT,UPDATE ON TABLE public.node_type_versions TO dewpoint_admin;

--
-- Name: TABLE platform_keys; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.platform_keys TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.platform_keys TO dewpoint_admin;

--
-- Name: TABLE platform_settings; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.platform_settings TO dewpoint_api;
GRANT SELECT ON TABLE public.platform_settings TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.platform_settings TO dewpoint_worker;
GRANT SELECT ON TABLE public.platform_settings TO dewpoint_admin;
GRANT SELECT ON TABLE public.platform_settings TO dewpoint_retention;

--
-- Name: TABLE plugin_calls; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE ON TABLE public.plugin_calls TO dewpoint_api;
GRANT SELECT ON TABLE public.plugin_calls TO dewpoint_worker;
GRANT SELECT ON TABLE public.plugin_calls TO dewpoint_admin;

--
-- Name: COLUMN plugin_calls.state; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(state) ON TABLE public.plugin_calls TO dewpoint_worker;

--
-- Name: COLUMN plugin_calls.claim_token; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(claim_token) ON TABLE public.plugin_calls TO dewpoint_worker;

--
-- Name: COLUMN plugin_calls.lease_until; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(lease_until) ON TABLE public.plugin_calls TO dewpoint_worker;

--
-- Name: COLUMN plugin_calls.result_ct; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(result_ct) ON TABLE public.plugin_calls TO dewpoint_worker;
GRANT UPDATE(result_ct) ON TABLE public.plugin_calls TO dewpoint_admin;

--
-- Name: COLUMN plugin_calls.error; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(error) ON TABLE public.plugin_calls TO dewpoint_worker;

--
-- Name: TABLE plugin_manifests; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.plugin_manifests TO dewpoint_api;
GRANT SELECT ON TABLE public.plugin_manifests TO dewpoint_worker;
GRANT SELECT ON TABLE public.plugin_manifests TO dewpoint_dispatch;
GRANT SELECT,INSERT,UPDATE ON TABLE public.plugin_manifests TO dewpoint_admin;

--
-- Name: TABLE rate_buckets; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.rate_buckets TO dewpoint_worker;
GRANT SELECT ON TABLE public.rate_buckets TO dewpoint_api;

--
-- Name: TABLE rate_scope_keys; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.rate_scope_keys TO dewpoint_worker;
GRANT SELECT ON TABLE public.rate_scope_keys TO dewpoint_api;
GRANT SELECT ON TABLE public.rate_scope_keys TO dewpoint_admin;

--
-- Name: COLUMN rate_scope_keys.sealed; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(sealed) ON TABLE public.rate_scope_keys TO dewpoint_admin;

--
-- Name: TABLE recovery_codes; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.recovery_codes TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.recovery_codes TO dewpoint_admin;

--
-- Name: TABLE retention_sweep_tenants; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.retention_sweep_tenants TO dewpoint_retention;

--
-- Name: TABLE retention_sweeps; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.retention_sweeps TO dewpoint_retention;
GRANT SELECT ON TABLE public.retention_sweeps TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.retention_sweeps TO dewpoint_admin;

--
-- Name: SEQUENCE retention_sweeps_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT USAGE ON SEQUENCE public.retention_sweeps_id_seq TO dewpoint_retention;

--
-- Name: TABLE run_duration_limits; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.run_duration_limits TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.run_duration_limits TO dewpoint_admin;

--
-- Name: TABLE run_inputs; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.run_inputs TO dewpoint_dispatch;
GRANT SELECT,INSERT ON TABLE public.run_inputs TO dewpoint_worker;
GRANT SELECT,INSERT ON TABLE public.run_inputs TO dewpoint_api;
GRANT SELECT,DELETE ON TABLE public.run_inputs TO dewpoint_retention;
GRANT SELECT ON TABLE public.run_inputs TO dewpoint_admin;

--
-- Name: COLUMN run_inputs.ciphertext; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ciphertext) ON TABLE public.run_inputs TO dewpoint_admin;

--
-- Name: TABLE run_requests; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.run_requests TO dewpoint_api;
GRANT SELECT,INSERT,UPDATE ON TABLE public.run_requests TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.run_requests TO dewpoint_admin;
GRANT SELECT,DELETE ON TABLE public.run_requests TO dewpoint_retention;

--
-- Name: COLUMN run_requests.status; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(status) ON TABLE public.run_requests TO dewpoint_api;
GRANT UPDATE(status) ON TABLE public.run_requests TO dewpoint_admin;

--
-- Name: COLUMN run_requests.reason; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(reason) ON TABLE public.run_requests TO dewpoint_api;
GRANT UPDATE(reason) ON TABLE public.run_requests TO dewpoint_admin;

--
-- Name: COLUMN run_requests.ended_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ended_at) ON TABLE public.run_requests TO dewpoint_api;
GRANT UPDATE(ended_at) ON TABLE public.run_requests TO dewpoint_admin;

--
-- Name: COLUMN run_requests.cancel_requested_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(cancel_requested_at) ON TABLE public.run_requests TO dewpoint_api;

--
-- Name: TABLE run_secret_index; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.run_secret_index TO dewpoint_dispatch;
GRANT SELECT,INSERT,UPDATE ON TABLE public.run_secret_index TO dewpoint_worker;
GRANT SELECT,INSERT,UPDATE ON TABLE public.run_secret_index TO dewpoint_api;
GRANT SELECT,DELETE ON TABLE public.run_secret_index TO dewpoint_retention;
GRANT SELECT ON TABLE public.run_secret_index TO dewpoint_admin;

--
-- Name: COLUMN run_secret_index.ciphertext; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ciphertext) ON TABLE public.run_secret_index TO dewpoint_admin;

--
-- Name: TABLE run_slots; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.run_slots TO dewpoint_api;
GRANT SELECT,INSERT,DELETE ON TABLE public.run_slots TO dewpoint_dispatch;
GRANT SELECT,DELETE ON TABLE public.run_slots TO dewpoint_worker;

--
-- Name: TABLE run_step_connections; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.run_step_connections TO dewpoint_worker;
GRANT SELECT ON TABLE public.run_step_connections TO dewpoint_api;

--
-- Name: TABLE run_steps; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.run_steps TO dewpoint_worker;
GRANT SELECT ON TABLE public.run_steps TO dewpoint_api;

--
-- Name: COLUMN run_steps.run_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(run_id) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: COLUMN run_steps.iteration_key; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(iteration_key) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: COLUMN run_steps.status; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(status),UPDATE(status) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: COLUMN run_steps.ended_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ended_at) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: COLUMN run_steps.error_code; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(error_code) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: COLUMN run_steps.error_message; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(error_message) ON TABLE public.run_steps TO dewpoint_dispatch;

--
-- Name: TABLE runs; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.runs TO dewpoint_dispatch;
GRANT SELECT,INSERT,UPDATE ON TABLE public.runs TO dewpoint_worker;
GRANT SELECT ON TABLE public.runs TO dewpoint_api;
GRANT SELECT ON TABLE public.runs TO dewpoint_admin;
GRANT SELECT,DELETE ON TABLE public.runs TO dewpoint_retention;

--
-- Name: TABLE schedule_incarnations; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.schedule_incarnations TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.schedule_incarnations TO dewpoint_api;

--
-- Name: COLUMN schedule_incarnations.misses; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(misses) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.created_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(created_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.landed_generation; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(landed_generation) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.landed_row_generation; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(landed_row_generation) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.landed_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(landed_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.landed_paused; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(landed_paused) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.unpause_sent_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(unpause_sent_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.seen_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(seen_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.checked_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(checked_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.misses_checked_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(misses_checked_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.retired_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(retired_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: COLUMN schedule_incarnations.misses_tried_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(misses_tried_at) ON TABLE public.schedule_incarnations TO dewpoint_dispatch;

--
-- Name: TABLE schedule_intervals; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.schedule_intervals TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.schedule_intervals TO dewpoint_api;

--
-- Name: SEQUENCE schedule_intervals_id_seq; Type: ACL; Schema: public; Owner: -
--

GRANT USAGE ON SEQUENCE public.schedule_intervals_id_seq TO dewpoint_dispatch;

--
-- Name: TABLE schedule_inventory_cutover; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.schedule_inventory_cutover TO dewpoint_admin;
GRANT SELECT ON TABLE public.schedule_inventory_cutover TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.schedule_inventory_cutover TO dewpoint_retention;
GRANT SELECT ON TABLE public.schedule_inventory_cutover TO dewpoint_api;

--
-- Name: TABLE schedules; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.schedules TO dewpoint_api;
GRANT SELECT ON TABLE public.schedules TO dewpoint_dispatch;
GRANT SELECT,DELETE ON TABLE public.schedules TO dewpoint_retention;
GRANT SELECT ON TABLE public.schedules TO dewpoint_admin;

--
-- Name: COLUMN schedules.cron; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(cron) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.every_s; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(every_s) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.offset_s; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(offset_s) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.time_zone; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(time_zone) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.catchup_window_s; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(catchup_window_s) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.mode; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(mode) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.input; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(input) ON TABLE public.schedules TO dewpoint_api;
GRANT UPDATE(input) ON TABLE public.schedules TO dewpoint_admin;

--
-- Name: COLUMN schedules.enabled; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(enabled) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.generation; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(generation) ON TABLE public.schedules TO dewpoint_api;
GRANT UPDATE(generation) ON TABLE public.schedules TO dewpoint_admin;

--
-- Name: COLUMN schedules.synced_generation; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(synced_generation) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.misses; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(misses) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.misses_checked_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(misses_checked_at) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.sync_error; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(sync_error) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.sync_error_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(sync_error_at) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.updated_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(updated_at) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.deleted_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(deleted_at) ON TABLE public.schedules TO dewpoint_api;

--
-- Name: COLUMN schedules.action_key_version; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(action_key_version) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.creation_misses; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(creation_misses) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.sync_visited_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(sync_visited_at) ON TABLE public.schedules TO dewpoint_dispatch;

--
-- Name: COLUMN schedules.names; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(names) ON TABLE public.schedules TO dewpoint_api;
GRANT UPDATE(names) ON TABLE public.schedules TO dewpoint_admin;

--
-- Name: TABLE sessions; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.sessions TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.sessions TO dewpoint_admin;

--
-- Name: TABLE step_outputs; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.step_outputs TO dewpoint_worker;
GRANT SELECT,DELETE ON TABLE public.step_outputs TO dewpoint_retention;
GRANT SELECT ON TABLE public.step_outputs TO dewpoint_admin;

--
-- Name: COLUMN step_outputs.ciphertext; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(ciphertext) ON TABLE public.step_outputs TO dewpoint_admin;

--
-- Name: TABLE tenant_event_counters; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.tenant_event_counters TO dewpoint_api;
GRANT SELECT ON TABLE public.tenant_event_counters TO dewpoint_dispatch;

--
-- Name: COLUMN tenant_event_counters.tenant_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(tenant_id) ON TABLE public.tenant_event_counters TO dewpoint_retention;

--
-- Name: COLUMN tenant_event_counters.pending_events; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(pending_events) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;
GRANT UPDATE(pending_events) ON TABLE public.tenant_event_counters TO dewpoint_api;
GRANT SELECT(pending_events),UPDATE(pending_events) ON TABLE public.tenant_event_counters TO dewpoint_retention;

--
-- Name: COLUMN tenant_event_counters.pending_bytes; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(pending_bytes) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;
GRANT UPDATE(pending_bytes) ON TABLE public.tenant_event_counters TO dewpoint_api;
GRANT SELECT(pending_bytes),UPDATE(pending_bytes) ON TABLE public.tenant_event_counters TO dewpoint_retention;

--
-- Name: COLUMN tenant_event_counters.retained_events; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(retained_events) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;
GRANT SELECT(retained_events),UPDATE(retained_events) ON TABLE public.tenant_event_counters TO dewpoint_retention;

--
-- Name: COLUMN tenant_event_counters.retained_bytes; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(retained_bytes) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;
GRANT SELECT(retained_bytes),UPDATE(retained_bytes) ON TABLE public.tenant_event_counters TO dewpoint_retention;

--
-- Name: COLUMN tenant_event_counters.recounted_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(recounted_at) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;

--
-- Name: COLUMN tenant_event_counters.recount_tried_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(recount_tried_at) ON TABLE public.tenant_event_counters TO dewpoint_dispatch;

--
-- Name: TABLE tenant_event_keys; Type: ACL; Schema: public; Owner: -
--

GRANT INSERT ON TABLE public.tenant_event_keys TO dewpoint_api;
GRANT SELECT,INSERT,DELETE ON TABLE public.tenant_event_keys TO dewpoint_admin;
GRANT SELECT ON TABLE public.tenant_event_keys TO dewpoint_dispatch;

--
-- Name: COLUMN tenant_event_keys.tenant_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(tenant_id) ON TABLE public.tenant_event_keys TO dewpoint_api;

--
-- Name: COLUMN tenant_event_keys.version; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(version) ON TABLE public.tenant_event_keys TO dewpoint_api;

--
-- Name: COLUMN tenant_event_keys.public_key; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(public_key) ON TABLE public.tenant_event_keys TO dewpoint_api;

--
-- Name: COLUMN tenant_event_keys.private_sealed; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(private_sealed) ON TABLE public.tenant_event_keys TO dewpoint_admin;

--
-- Name: COLUMN tenant_event_keys.created_at; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(created_at) ON TABLE public.tenant_event_keys TO dewpoint_api;

--
-- Name: TABLE tenant_retention; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.tenant_retention TO dewpoint_api;
GRANT SELECT ON TABLE public.tenant_retention TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.tenant_retention TO dewpoint_retention;

--
-- Name: COLUMN tenant_retention.runs_days; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(runs_days) ON TABLE public.tenant_retention TO dewpoint_api;

--
-- Name: COLUMN tenant_retention.updated_by; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(updated_by) ON TABLE public.tenant_retention TO dewpoint_api;

--
-- Name: COLUMN tenant_retention.updated_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(updated_at) ON TABLE public.tenant_retention TO dewpoint_api;

--
-- Name: TABLE tenant_run_limits; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT ON TABLE public.tenant_run_limits TO dewpoint_api;
GRANT SELECT,INSERT,UPDATE ON TABLE public.tenant_run_limits TO dewpoint_dispatch;

--
-- Name: TABLE tenants; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.tenants TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.tenants TO dewpoint_admin;
GRANT SELECT ON TABLE public.tenants TO dewpoint_worker;
GRANT SELECT ON TABLE public.tenants TO dewpoint_dispatch;

--
-- Name: COLUMN tenants.id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(id) ON TABLE public.tenants TO dewpoint_retention;

--
-- Name: TABLE tick_cutover; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.tick_cutover TO dewpoint_admin;

--
-- Name: TABLE trigger_bindings; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE ON TABLE public.trigger_bindings TO dewpoint_api;
GRANT SELECT ON TABLE public.trigger_bindings TO dewpoint_dispatch;

--
-- Name: COLUMN trigger_bindings.filter; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(filter) ON TABLE public.trigger_bindings TO dewpoint_api;

--
-- Name: COLUMN trigger_bindings.enabled; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(enabled) ON TABLE public.trigger_bindings TO dewpoint_api;

--
-- Name: TABLE user_mfa; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.user_mfa TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.user_mfa TO dewpoint_admin;

--
-- Name: TABLE users; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.users TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.users TO dewpoint_admin;

--
-- Name: TABLE webauthn_challenges; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.webauthn_challenges TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.webauthn_challenges TO dewpoint_admin;

--
-- Name: TABLE webauthn_credentials; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.webauthn_credentials TO dewpoint_api;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.webauthn_credentials TO dewpoint_admin;

--
-- Name: TABLE webhook_endpoints; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.webhook_endpoints TO dewpoint_api;
GRANT SELECT ON TABLE public.webhook_endpoints TO dewpoint_dispatch;

--
-- Name: COLUMN webhook_endpoints.id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(id) ON TABLE public.webhook_endpoints TO dewpoint_retention;
GRANT SELECT(id) ON TABLE public.webhook_endpoints TO dewpoint_admin;

--
-- Name: COLUMN webhook_endpoints.tenant_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(tenant_id) ON TABLE public.webhook_endpoints TO dewpoint_retention;

--
-- Name: COLUMN webhook_endpoints.name; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(name) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.enabled; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(enabled) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.bearer_digest; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(bearer_digest) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.hmac_secret; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(hmac_secret) ON TABLE public.webhook_endpoints TO dewpoint_api;
GRANT SELECT(hmac_secret),UPDATE(hmac_secret) ON TABLE public.webhook_endpoints TO dewpoint_admin;

--
-- Name: COLUMN webhook_endpoints.signature_header; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(signature_header) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.timestamp_header; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(timestamp_header) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.tolerance_s; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(tolerance_s) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.allowlist; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(allowlist) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.body_limit; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(body_limit) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.dedupe_key; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(dedupe_key),UPDATE(dedupe_key) ON TABLE public.webhook_endpoints TO dewpoint_admin;

--
-- Name: COLUMN webhook_endpoints.byte_burst; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(byte_burst) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: COLUMN webhook_endpoints.pending_events; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(pending_events) ON TABLE public.webhook_endpoints TO dewpoint_dispatch;
GRANT UPDATE(pending_events) ON TABLE public.webhook_endpoints TO dewpoint_api;
GRANT SELECT(pending_events),UPDATE(pending_events) ON TABLE public.webhook_endpoints TO dewpoint_retention;

--
-- Name: COLUMN webhook_endpoints.pending_bytes; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(pending_bytes) ON TABLE public.webhook_endpoints TO dewpoint_dispatch;
GRANT UPDATE(pending_bytes) ON TABLE public.webhook_endpoints TO dewpoint_api;
GRANT SELECT(pending_bytes),UPDATE(pending_bytes) ON TABLE public.webhook_endpoints TO dewpoint_retention;

--
-- Name: COLUMN webhook_endpoints.retained_events; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(retained_events) ON TABLE public.webhook_endpoints TO dewpoint_dispatch;
GRANT SELECT(retained_events),UPDATE(retained_events) ON TABLE public.webhook_endpoints TO dewpoint_retention;

--
-- Name: COLUMN webhook_endpoints.retained_bytes; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(retained_bytes) ON TABLE public.webhook_endpoints TO dewpoint_dispatch;
GRANT SELECT(retained_bytes),UPDATE(retained_bytes) ON TABLE public.webhook_endpoints TO dewpoint_retention;

--
-- Name: COLUMN webhook_endpoints.updated_at; Type: ACL; Schema: public; Owner: -
--

GRANT UPDATE(updated_at) ON TABLE public.webhook_endpoints TO dewpoint_api;

--
-- Name: TABLE work_failures; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.work_failures TO dewpoint_dispatch;
GRANT DELETE ON TABLE public.work_failures TO dewpoint_retention;

--
-- Name: COLUMN work_failures.tenant_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(tenant_id) ON TABLE public.work_failures TO dewpoint_retention;

--
-- Name: COLUMN work_failures.kind; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(kind) ON TABLE public.work_failures TO dewpoint_retention;

--
-- Name: COLUMN work_failures.item_id; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT(item_id) ON TABLE public.work_failures TO dewpoint_retention;

--
-- Name: TABLE worker_instances; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.worker_instances TO dewpoint_worker;
GRANT SELECT ON TABLE public.worker_instances TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.worker_instances TO dewpoint_admin;

--
-- Name: TABLE workflow_versions; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT ON TABLE public.workflow_versions TO dewpoint_api;
GRANT SELECT ON TABLE public.workflow_versions TO dewpoint_worker;
GRANT SELECT ON TABLE public.workflow_versions TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.workflow_versions TO dewpoint_admin;

--
-- Name: TABLE workflows; Type: ACL; Schema: public; Owner: -
--

GRANT SELECT,INSERT,UPDATE ON TABLE public.workflows TO dewpoint_api;
GRANT SELECT ON TABLE public.workflows TO dewpoint_worker;
GRANT SELECT ON TABLE public.workflows TO dewpoint_dispatch;
GRANT SELECT ON TABLE public.workflows TO dewpoint_admin;

--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: -; Owner: -
--

ALTER DEFAULT PRIVILEGES FOR ROLE test REVOKE ALL ON FUNCTIONS FROM PUBLIC;

--
-- The rows a new database starts with
--

INSERT INTO public.cel_profiles (profile) VALUES ('cel-cpp-0.1.3/fn-1/cls-1');
INSERT INTO public.ingress_budget (id, outstanding, active) VALUES (1, 0, 0);

-- Two cutovers an upgrade from an earlier schema recorded by hand: a new database is past both from its first day.
INSERT INTO public.tick_cutover DEFAULT VALUES;
INSERT INTO public.schedule_inventory_cutover DEFAULT VALUES;
