{#- Use a custom schema name verbatim (seeds go to `raw`, matching the sources'
    Oracle owner) instead of dbt's default `<target schema>_<custom schema>`. -#}
{% macro generate_schema_name(custom_schema_name, node) -%}
    {{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}
