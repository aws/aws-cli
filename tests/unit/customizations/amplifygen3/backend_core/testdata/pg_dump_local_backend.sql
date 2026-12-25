--
-- PostgreSQL database dump
--

\restrict fixturekey

-- Dumped from database version 17.12
-- Dumped by pg_dump version 17.12

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: extensions; Type: SCHEMA; Schema: -; Owner: postgres
--

CREATE SCHEMA extensions;


ALTER SCHEMA extensions OWNER TO postgres;

--
-- Name: shop; Type: SCHEMA; Schema: -; Owner: amplify_admin
--

CREATE SCHEMA shop;


ALTER SCHEMA shop OWNER TO amplify_admin;

--
-- Name: add_one(integer); Type: FUNCTION; Schema: public; Owner: amplify_admin
--

CREATE FUNCTION public.add_one(integer) RETURNS integer
    LANGUAGE sql
    BEGIN ATOMIC
 SELECT ($1 + 1);
END;


ALTER FUNCTION public.add_one(integer) OWNER TO amplify_admin;

--
-- Name: fake_body(); Type: FUNCTION; Schema: public; Owner: amplify_admin
--

CREATE FUNCTION public.fake_body() RETURNS text
    LANGUAGE sql
    AS $$
select '
--
-- Name: fake_body; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER fake_body ON ddl_command_end
   EXECUTE FUNCTION amplify.f();
'::text
$$;


ALTER FUNCTION public.fake_body() OWNER TO amplify_admin;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: doc_lines; Type: TABLE; Schema: public; Owner: amplify_admin
--

CREATE TABLE public.doc_lines (
    line text
);


ALTER TABLE public.doc_lines OWNER TO amplify_admin;

--
-- Name: TABLE doc_lines; Type: COMMENT; Schema: public; Owner: amplify_admin
--

COMMENT ON TABLE public.doc_lines IS '
--
-- Name: fake_comment; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER fake_comment ON ddl_command_end
   EXECUTE FUNCTION amplify.f();


ALTER EVENT TRIGGER fake_comment OWNER TO postgres;
';


--
-- Name: COLUMN doc_lines.line; Type: COMMENT; Schema: public; Owner: amplify_admin
--

COMMENT ON COLUMN public.doc_lines.line IS 'C:\';


--
-- Name: doc_count; Type: MATERIALIZED VIEW; Schema: public; Owner: amplify_admin
--

CREATE MATERIALIZED VIEW public.doc_count AS
 SELECT count(*) AS n
   FROM public.doc_lines
  WITH NO DATA;


ALTER MATERIALIZED VIEW public.doc_count OWNER TO amplify_admin;

--
-- Name: notes; Type: TABLE; Schema: public; Owner: amplify_admin
--

CREATE TABLE public.notes (
    id bigint NOT NULL,
    owner uuid DEFAULT gen_random_uuid() NOT NULL,
    body text NOT NULL
);


ALTER TABLE public.notes OWNER TO amplify_admin;

--
-- Name: TABLE notes; Type: COMMENT; Schema: public; Owner: amplify_admin
--

COMMENT ON TABLE public.notes IS 'customer notes';


--
-- Name: note_bodies; Type: VIEW; Schema: public; Owner: amplify_admin
--

CREATE VIEW public.note_bodies WITH (security_invoker='true') AS
 SELECT body
   FROM public.notes;


ALTER VIEW public.note_bodies OWNER TO amplify_admin;

--
-- Name: notes_id_seq; Type: SEQUENCE; Schema: public; Owner: amplify_admin
--

ALTER TABLE public.notes ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.notes_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: odd -- -- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own; Type: TABLE; Schema: public; Owner: amplify_admin
--

CREATE TABLE public."odd
--
-- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own" (
    id integer,
    "price$" integer
);


ALTER TABLE public."odd
--
-- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own" OWNER TO amplify_admin;

--
-- Name: quoted_view; Type: VIEW; Schema: public; Owner: amplify_admin
--

CREATE VIEW public.quoted_view WITH (security_invoker='true') AS
 SELECT 'it''s $x$ "q" -- not a comment'::text AS s,
    'C:\'::text AS path;


ALTER VIEW public.quoted_view OWNER TO amplify_admin;

--
-- Name: orders; Type: TABLE; Schema: shop; Owner: amplify_admin
--

CREATE TABLE shop.orders (
    id integer NOT NULL,
    total numeric
);


ALTER TABLE shop.orders OWNER TO amplify_admin;

--
-- Data for Name: doc_lines; Type: TABLE DATA; Schema: public; Owner: amplify_admin
--

COPY public.doc_lines (line) FROM stdin;
--
-- Name: fake_copy; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER fake_copy ON ddl_command_end
   EXECUTE FUNCTION amplify.f();


ALTER EVENT TRIGGER fake_copy OWNER TO postgres;
\\.
\N
\.


--
-- Data for Name: notes; Type: TABLE DATA; Schema: public; Owner: amplify_admin
--

COPY public.notes (id, owner, body) FROM stdin;
1	39f6a458-0219-4cdf-9ee8-5de3ef19ea2e	hello
2	56b83e08-2a8a-4009-bd7b-a97e39ef1105	world
\.


--
-- Data for Name: odd -- -- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own; Type: TABLE DATA; Schema: public; Owner: amplify_admin
--

COPY public."odd
--
-- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own" (id, "price$") FROM stdin;
\.


--
-- Data for Name: orders; Type: TABLE DATA; Schema: shop; Owner: amplify_admin
--

COPY shop.orders (id, total) FROM stdin;
1	9.5
\.


--
-- Name: notes_id_seq; Type: SEQUENCE SET; Schema: public; Owner: amplify_admin
--

SELECT pg_catalog.setval('public.notes_id_seq', 2, true);


--
-- Name: 16721; Type: BLOB METADATA; Schema: -; Owner: amplify_admin
--

SELECT pg_catalog.lo_create('16721');

ALTER LARGE OBJECT 16721 OWNER TO amplify_admin;

--
-- Data for Name: 16721; Type: BLOBS; Schema: -; Owner: amplify_admin
--

BEGIN;

SELECT pg_catalog.lo_open('16721', 131072);
SELECT pg_catalog.lowrite(0, '\x697427730a2d2d0a2d2d204e616d653a2066616b655f6c6f3b20547970653a204556454e5420545249474745523b20536368656d613a202d3b204f776e65723a20706f7374677265730a2d2d0a');
SELECT pg_catalog.lo_close(0);

COMMIT;

--
-- Name: notes notes_pkey; Type: CONSTRAINT; Schema: public; Owner: amplify_admin
--

ALTER TABLE ONLY public.notes
    ADD CONSTRAINT notes_pkey PRIMARY KEY (id);


--
-- Name: orders orders_pkey; Type: CONSTRAINT; Schema: shop; Owner: amplify_admin
--

ALTER TABLE ONLY shop.orders
    ADD CONSTRAINT orders_pkey PRIMARY KEY (id);


--
-- Name: doc_lines; Type: ROW SECURITY; Schema: public; Owner: amplify_admin
--

ALTER TABLE public.doc_lines ENABLE ROW LEVEL SECURITY;

--
-- Name: notes; Type: ROW SECURITY; Schema: public; Owner: amplify_admin
--

ALTER TABLE public.notes ENABLE ROW LEVEL SECURITY;

--
-- Name: notes notes_owner; Type: POLICY; Schema: public; Owner: amplify_admin
--

CREATE POLICY notes_owner ON public.notes TO authenticated USING (true) WITH CHECK (true);


--
-- Name: odd -- -- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own; Type: ROW SECURITY; Schema: public; Owner: amplify_admin
--

ALTER TABLE public."odd
--
-- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own" ENABLE ROW LEVEL SECURITY;

--
-- Name: orders; Type: ROW SECURITY; Schema: shop; Owner: amplify_admin
--

ALTER TABLE shop.orders ENABLE ROW LEVEL SECURITY;

--
-- Name: SCHEMA extensions; Type: ACL; Schema: -; Owner: postgres
--

GRANT USAGE ON SCHEMA extensions TO amplify_admin;
GRANT USAGE ON SCHEMA extensions TO service_role;
GRANT USAGE ON SCHEMA extensions TO authenticator;
GRANT USAGE ON SCHEMA extensions TO authenticated;
GRANT USAGE ON SCHEMA extensions TO anon;


--
-- Name: SCHEMA public; Type: ACL; Schema: -; Owner: pg_database_owner
--

REVOKE USAGE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO authenticator;
GRANT USAGE ON SCHEMA public TO anon;
GRANT USAGE ON SCHEMA public TO authenticated;
GRANT USAGE ON SCHEMA public TO service_role;
GRANT ALL ON SCHEMA public TO amplify_admin;


--
-- Name: FUNCTION add_one(integer); Type: ACL; Schema: public; Owner: amplify_admin
--

REVOKE ALL ON FUNCTION public.add_one(integer) FROM PUBLIC;
GRANT ALL ON FUNCTION public.add_one(integer) TO service_role;


--
-- Name: FUNCTION fake_body(); Type: ACL; Schema: public; Owner: amplify_admin
--

REVOKE ALL ON FUNCTION public.fake_body() FROM PUBLIC;
GRANT ALL ON FUNCTION public.fake_body() TO service_role;


--
-- Name: TABLE doc_lines; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public.doc_lines TO service_role;


--
-- Name: TABLE doc_count; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public.doc_count TO service_role;


--
-- Name: TABLE notes; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public.notes TO service_role;
GRANT SELECT,INSERT ON TABLE public.notes TO authenticated;


--
-- Name: TABLE note_bodies; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public.note_bodies TO service_role;


--
-- Name: SEQUENCE notes_id_seq; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT ALL ON SEQUENCE public.notes_id_seq TO service_role;


--
-- Name: TABLE "odd -- -- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own"; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public."odd
--
-- Name: fake_ident; Type: EVENT TRIGGER; Schema: -; Own" TO service_role;


--
-- Name: TABLE quoted_view; Type: ACL; Schema: public; Owner: amplify_admin
--

GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLE public.quoted_view TO service_role;


--
-- Name: DEFAULT PRIVILEGES FOR SEQUENCES; Type: DEFAULT ACL; Schema: public; Owner: amplify
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT ALL ON SEQUENCES TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT SELECT,USAGE ON SEQUENCES TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR SEQUENCES; Type: DEFAULT ACL; Schema: public; Owner: amplify_admin
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin IN SCHEMA public GRANT ALL ON SEQUENCES TO service_role;


--
-- Name: DEFAULT PRIVILEGES FOR SEQUENCES; Type: DEFAULT ACL; Schema: public; Owner: service_role
--

ALTER DEFAULT PRIVILEGES FOR ROLE service_role IN SCHEMA public GRANT SELECT,USAGE ON SEQUENCES TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: public; Owner: amplify
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT ALL ON FUNCTIONS TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT ALL ON FUNCTIONS TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: public; Owner: amplify_admin
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin IN SCHEMA public GRANT ALL ON FUNCTIONS TO service_role;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: public; Owner: service_role
--

ALTER DEFAULT PRIVILEGES FOR ROLE service_role IN SCHEMA public GRANT ALL ON FUNCTIONS TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR TABLES; Type: DEFAULT ACL; Schema: public; Owner: amplify
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE amplify IN SCHEMA public GRANT SELECT,INSERT,DELETE,UPDATE ON TABLES TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR TABLES; Type: DEFAULT ACL; Schema: public; Owner: amplify_admin
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin IN SCHEMA public GRANT SELECT ON TABLES TO anon;
ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin IN SCHEMA public GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLES TO service_role;


--
-- Name: DEFAULT PRIVILEGES FOR TABLES; Type: DEFAULT ACL; Schema: public; Owner: postgres
--

ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT SELECT ON TABLES TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR TABLES; Type: DEFAULT ACL; Schema: public; Owner: service_role
--

ALTER DEFAULT PRIVILEGES FOR ROLE service_role IN SCHEMA public GRANT SELECT,INSERT,DELETE,TRUNCATE,UPDATE ON TABLES TO service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE service_role IN SCHEMA public GRANT SELECT,INSERT,DELETE,UPDATE ON TABLES TO amplify_admin;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: -; Owner: amplify
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify REVOKE ALL ON FUNCTIONS FROM PUBLIC;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: -; Owner: amplify_admin
--

ALTER DEFAULT PRIVILEGES FOR ROLE amplify_admin REVOKE ALL ON FUNCTIONS FROM PUBLIC;


--
-- Name: DEFAULT PRIVILEGES FOR FUNCTIONS; Type: DEFAULT ACL; Schema: -; Owner: service_role
--

ALTER DEFAULT PRIVILEGES FOR ROLE service_role REVOKE ALL ON FUNCTIONS FROM PUBLIC;


--
-- Name: Fixture "quoted" trigger; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER "Fixture ""quoted"" trigger" ON sql_drop
   EXECUTE FUNCTION amplify.fixture_noop();

ALTER EVENT TRIGGER "Fixture ""quoted"" trigger" DISABLE;


ALTER EVENT TRIGGER "Fixture ""quoted"" trigger" OWNER TO postgres;

--
-- Name: EVENT TRIGGER "Fixture ""quoted"" trigger"; Type: COMMENT; Schema: -; Owner: postgres
--

COMMENT ON EVENT TRIGGER "Fixture ""quoted"" trigger" IS 'An event trigger''s
multi-line comment';


--
-- Name: amplify_auth_objects_to_amplify_auth; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER amplify_auth_objects_to_amplify_auth ON ddl_command_end
         WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO', 'CREATE SEQUENCE')
   EXECUTE FUNCTION amplify.auth_objects_to_amplify_auth();


ALTER EVENT TRIGGER amplify_auth_objects_to_amplify_auth OWNER TO postgres;

--
-- Name: amplify_auto_enable_rls; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER amplify_auto_enable_rls ON ddl_command_end
         WHEN TAG IN ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO', 'CREATE SCHEMA')
   EXECUTE FUNCTION amplify.auto_enable_rls();


ALTER EVENT TRIGGER amplify_auto_enable_rls OWNER TO postgres;

--
-- Name: amplify_reserved_schema_names; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER amplify_reserved_schema_names ON ddl_command_end
         WHEN TAG IN ('CREATE SCHEMA', 'ALTER SCHEMA')
   EXECUTE FUNCTION amplify.refuse_reserved_schema_names();


ALTER EVENT TRIGGER amplify_reserved_schema_names OWNER TO postgres;

--
-- Name: amplify_views_security_invoker; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER amplify_views_security_invoker ON ddl_command_end
         WHEN TAG IN ('CREATE VIEW', 'CREATE SCHEMA')
   EXECUTE FUNCTION amplify.views_security_invoker();


ALTER EVENT TRIGGER amplify_views_security_invoker OWNER TO postgres;

--
-- Name: fixture_always; Type: EVENT TRIGGER; Schema: -; Owner: postgres
--

CREATE EVENT TRIGGER fixture_always ON ddl_command_start
         WHEN TAG IN ('DROP TABLE')
   EXECUTE FUNCTION amplify.fixture_noop();

ALTER EVENT TRIGGER fixture_always ENABLE ALWAYS;


ALTER EVENT TRIGGER fixture_always OWNER TO postgres;

--
-- Name: doc_count; Type: MATERIALIZED VIEW DATA; Schema: public; Owner: amplify_admin
--

REFRESH MATERIALIZED VIEW public.doc_count;


--
-- PostgreSQL database dump complete
--

\unrestrict fixturekey
