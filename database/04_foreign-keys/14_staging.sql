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

SET default_tablespace = '';

--
-- Name: duplicate_candidate duplicate_candidate_release_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.duplicate_candidate
    ADD CONSTRAINT duplicate_candidate_release_id_fkey FOREIGN KEY (release_id) REFERENCES catalog.release(release_id);


--
-- Name: import_batch import_batch_user_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.import_batch
    ADD CONSTRAINT import_batch_user_id_fkey FOREIGN KEY (user_id) REFERENCES users.app_user(user_id);


--
-- Name: stg_books stg_books_import_batch_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.stg_books
    ADD CONSTRAINT stg_books_import_batch_id_fkey FOREIGN KEY (import_batch_id) REFERENCES staging.import_batch(import_batch_id);


--
-- Name: stg_games stg_games_import_batch_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.stg_games
    ADD CONSTRAINT stg_games_import_batch_id_fkey FOREIGN KEY (import_batch_id) REFERENCES staging.import_batch(import_batch_id);


--
-- Name: stg_movies stg_movies_import_batch_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.stg_movies
    ADD CONSTRAINT stg_movies_import_batch_id_fkey FOREIGN KEY (import_batch_id) REFERENCES staging.import_batch(import_batch_id);


--
-- Name: stg_music stg_music_import_batch_id_fkey; Type: FK CONSTRAINT; Schema: staging; Owner: -
--

ALTER TABLE ONLY staging.stg_music
    ADD CONSTRAINT stg_music_import_batch_id_fkey FOREIGN KEY (import_batch_id) REFERENCES staging.import_batch(import_batch_id);


--
-- PostgreSQL database dump complete
--

\unrestrict DisableCodeExecution

