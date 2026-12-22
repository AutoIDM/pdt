-- One row for each record that the load job sends.
select id, name, lower(email) as email
from {{ source('tap_example', 'customers') }}
where email <> ''
