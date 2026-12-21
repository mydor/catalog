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
-- Data for Name: duplicate_candidate; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.duplicate_candidate (duplicate_candidate_id, source_table, source_record_id, release_id, match_score, resolution_status, created_at) FROM stdin;
\.


--
-- Data for Name: etl_job; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.etl_job (etl_job_id, import_batch_id, job_name, phase, started_at, completed_at, status, rows_processed, rows_loaded, rows_failed) FROM stdin;
\.


--
-- Data for Name: import_batch; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.import_batch (import_batch_id, user_id, source_host, source_ip, source_filename, source_sha256, import_started_at, import_completed_at, status) FROM stdin;
\.


--
-- Data for Name: stg_books; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.stg_books (stg_book_id, import_batch_id, source_row_number, title, series, edition, publication_year, page_count, barcode, isbn, format, publisher, authors, width_mm, height_mm, depth_mm, weight_g, added_on, updated_on, raw_record) FROM stdin;
\.


--
-- Data for Name: stg_games; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.stg_games (stg_game_id, import_batch_id, source_row_number, game_type, title, sort_title, part_number, publisher, series, players, barcode, isbn, serial_number, edition, age_rating, minimum_time, maximum_time, width_mm, height_mm, depth_mm, weight_g, box, added_on, updated_on, raw_record) FROM stdin;
\.


--
-- Data for Name: stg_movies; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.stg_movies (stg_movie_id, import_batch_id, source_row_number, media_format, title, sort_title, age_rating, barcode, isbn, runtime_minutes, release_year, discs, screen_format, edition, private, box, added_on, updated_on, raw_record) FROM stdin;
\.


--
-- Data for Name: stg_music; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.stg_music (stg_music_id, import_batch_id, source_row_number, media_format, artist, album_title, release_year, edition, discs, barcode, box, added_on, updated_on, raw_record) FROM stdin;
\.


--
-- Data for Name: validation_error; Type: TABLE DATA; Schema: staging; Owner: -
--

COPY staging.validation_error (validation_error_id, import_batch_id, source_table, source_record_id, error_code, error_message, created_at) FROM stdin;
\.


--
-- Name: duplicate_candidate_duplicate_candidate_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.duplicate_candidate_duplicate_candidate_id_seq', 1, false);


--
-- Name: etl_job_etl_job_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.etl_job_etl_job_id_seq', 1, false);


--
-- Name: import_batch_import_batch_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.import_batch_import_batch_id_seq', 1, false);


--
-- Name: stg_books_stg_book_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.stg_books_stg_book_id_seq', 1, false);


--
-- Name: stg_games_stg_game_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.stg_games_stg_game_id_seq', 1, false);


--
-- Name: stg_movies_stg_movie_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.stg_movies_stg_movie_id_seq', 1, false);


--
-- Name: stg_music_stg_music_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.stg_music_stg_music_id_seq', 1, false);


--
-- Name: validation_error_validation_error_id_seq; Type: SEQUENCE SET; Schema: staging; Owner: -
--

SELECT pg_catalog.setval('staging.validation_error_validation_error_id_seq', 1, false);


--
-- PostgreSQL database dump complete
--

\unrestrict DisableCodeExecution

