-- One-time Supabase PostgreSQL setup for Code-Sentinel.
-- Run this script once in the Supabase SQL Editor (as `postgres`) before starting the gateway.
-- Replace `<STRONG_PASSWORD>` before executing if you want to use a dedicated `prisma` role,
-- or connect directly with the Supabase Session Pooler `postgres.<project-ref>` URL.

CREATE EXTENSION IF NOT EXISTS "vector";

-- Optional isolated application role with BYPASSRLS (recommended for production):
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'prisma') THEN
        CREATE USER "prisma" WITH PASSWORD '<STRONG_PASSWORD>' BYPASSRLS CREATEDB;
    END IF;
END
$$;

GRANT "prisma" TO "postgres";
GRANT USAGE, CREATE ON SCHEMA public TO "prisma";
GRANT ALL ON ALL TABLES IN SCHEMA public TO "prisma";
GRANT ALL ON ALL ROUTINES IN SCHEMA public TO "prisma";
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "prisma";
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT ALL ON TABLES TO "prisma";
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT ALL ON ROUTINES TO "prisma";
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT ALL ON SEQUENCES TO "prisma";

-- Security-definer session & MFA helper functions inside `private` (not exposed via Supabase Data API).
CREATE SCHEMA IF NOT EXISTS private;

-- Is this Supabase Auth session still active? (called on authenticated /v1 requests)
CREATE OR REPLACE FUNCTION private.session_is_active(p_session_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT EXISTS (
    SELECT 1 FROM auth.sessions s
    WHERE s.id = p_session_id AND (s.not_after IS NULL OR s.not_after > now())
  )
$$;

-- Signed-in devices for the user (GET /v1/me/sessions)
CREATE OR REPLACE FUNCTION private.user_sessions(p_user_id uuid)
RETURNS TABLE (id uuid, created_at timestamptz, last_active_at timestamptz, user_agent text, ip text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT s.id, s.created_at, coalesce(s.updated_at, s.created_at), s.user_agent, host(s.ip)
    FROM auth.sessions s
   WHERE s.user_id = p_user_id AND (s.not_after IS NULL OR s.not_after > now())
   ORDER BY coalesce(s.updated_at, s.created_at) DESC
$$;

-- Sign a specific device out (DELETE /v1/me/sessions/{id})
CREATE OR REPLACE FUNCTION private.revoke_session(p_user_id uuid, p_session_id uuid) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = '' AS $$
  WITH gone AS (
    DELETE FROM auth.sessions s
    WHERE s.id = p_session_id AND s.user_id = p_user_id
    RETURNING 1
  )
  SELECT EXISTS (SELECT 1 FROM gone)
$$;

-- Whether the user has verified TOTP MFA enrolled (step-up guard on sensitive routes)
CREATE OR REPLACE FUNCTION private.user_has_totp(p_user_id uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = '' AS $$
  SELECT EXISTS (
    SELECT 1 FROM auth.mfa_factors f
    WHERE f.user_id = p_user_id AND f.factor_type = 'totp' AND f.status = 'verified'
  )
$$;

REVOKE ALL ON FUNCTION private.session_is_active(uuid), private.user_sessions(uuid),
  private.revoke_session(uuid, uuid), private.user_has_totp(uuid) FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA private TO "prisma", postgres;
GRANT EXECUTE ON FUNCTION private.session_is_active(uuid), private.user_sessions(uuid),
  private.revoke_session(uuid, uuid), private.user_has_totp(uuid) TO "prisma", postgres;
