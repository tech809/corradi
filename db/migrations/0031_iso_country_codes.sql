-- Erasmus+ usa EL (Grecia) y UK (Reino Unido); banderas y nombres del front esperan ISO
-- (GR, GB). Corrige las fichas ya guardadas; las nuevas se normalizan en
-- app.domain.project.normalize.
UPDATE projects SET country_code = 'GR' WHERE country_code = 'EL';
UPDATE projects SET country_code = 'GB' WHERE country_code = 'UK';
