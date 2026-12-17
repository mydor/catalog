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
-- Name: alias alias_contributor_id_fkey; Type: FK CONSTRAINT; Schema: authority; Owner: -
--

ALTER TABLE ONLY authority.alias
    ADD CONSTRAINT alias_contributor_id_fkey FOREIGN KEY (contributor_id) REFERENCES authority.contributor(contributor_id) ON DELETE CASCADE;


--
-- Name: contributor contributor_organization_id_fkey; Type: FK CONSTRAINT; Schema: authority; Owner: -
--

ALTER TABLE ONLY authority.contributor
    ADD CONSTRAINT contributor_organization_id_fkey FOREIGN KEY (organization_id) REFERENCES authority.organization(organization_id);


--
-- Name: contributor contributor_person_id_fkey; Type: FK CONSTRAINT; Schema: authority; Owner: -
--

ALTER TABLE ONLY authority.contributor
    ADD CONSTRAINT contributor_person_id_fkey FOREIGN KEY (person_id) REFERENCES authority.person(person_id);


--
-- PostgreSQL database dump complete
--

\unrestrict DisableCodeExecution

