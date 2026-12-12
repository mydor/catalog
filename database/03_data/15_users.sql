--
-- PostgreSQL database dump
--

\restrict DisableCodeExecution

-- Dumped from database version 18.4
-- Dumped by pg_dump version 18.7 (Ubuntu 18.7-1.pgdg24.04+5)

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
-- Data for Name: app_user; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.app_user (user_id, user_uuid, username, email, display_name, is_active, created_at, updated_at) FROM stdin;
\.


--
-- Data for Name: user_preference; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.user_preference (user_preference_id, user_id, preference_key, preference_value, created_at) FROM stdin;
\.


--
-- Data for Name: user_profile; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.user_profile (user_id, first_name, last_name, timezone_name, locale_code, created_at, updated_at) FROM stdin;
\.


--
-- Data for Name: user_role; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.user_role (user_role_id, role_code, role_name, created_at) FROM stdin;
\.


--
-- Data for Name: user_role_assignment; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.user_role_assignment (user_id, user_role_id, assigned_at) FROM stdin;
\.


--
-- Data for Name: user_session; Type: TABLE DATA; Schema: users; Owner: -
--

COPY users.user_session (session_id, user_id, created_at, expires_at, ip_address, user_agent) FROM stdin;
\.


--
-- Name: app_user_user_id_seq; Type: SEQUENCE SET; Schema: users; Owner: -
--

SELECT pg_catalog.setval('users.app_user_user_id_seq', 1, true);


--
-- Name: user_preference_user_preference_id_seq; Type: SEQUENCE SET; Schema: users; Owner: -
--

SELECT pg_catalog.setval('users.user_preference_user_preference_id_seq', 1, false);


--
-- Name: user_role_user_role_id_seq; Type: SEQUENCE SET; Schema: users; Owner: -
--

SELECT pg_catalog.setval('users.user_role_user_role_id_seq', 1, false);


--
-- PostgreSQL database dump complete
--

\unrestrict DisableCodeExecution

