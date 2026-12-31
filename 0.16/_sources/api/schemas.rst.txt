Schemas API
===========

``fastapi_restly.schemas`` implements the Pydantic schema layer: schema base
classes, the ``ReadOnly``, ``WriteOnly`` and ``CustomWrite`` field markers, the
``UTCDatetime`` field type and the ``in_utc()`` function for times in UTC, relationship
reference types, and schema generation from SQLAlchemy models.

.. seealso::

   :doc:`/relationships` covers ``MustExist`` checked foreign
   keys and the JSON format of ``IDRef`` / ``IDSchema`` relationship fields.
   :doc:`/schemas` describes schema bases, field markers, and
   aliases in prose.

.. py:data:: fastapi_restly.schemas.ALL_COLUMNS

   The value of ``schema`` for a view whose main schema Restly generates from
   the model, with one field for each column:
   ``schema = fr.schemas.ALL_COLUMNS``. A client can then read each column,
   and write each column that :func:`derive_schema` does not mark
   ``ReadOnly``. See :ref:`write-or-generate`.

.. py:data:: fastapi_restly.schemas.ReadOnly

   Marks a field as excluded from generated create and update schemas.
   The field remains available in responses.

.. py:data:: fastapi_restly.schemas.WriteOnly

   Marks a field as input-only by setting Pydantic's serialization exclusion.
   See :ref:`json-document-columns` for restrictions inside JSON documents.

.. py:data:: fastapi_restly.schemas.CustomWrite

   Marks a field that the code of your app writes. Restly validates the field
   and does not copy it onto the model. See :ref:`custom-write`.

.. automodule:: fastapi_restly.schemas
   :members:
   :undoc-members:
   :show-inheritance:
   :exclude-members: ALL_COLUMNS, readonly_marker, writeonly_marker, customwrite_marker, getattrs, rebase_with_model_config, set_schema_title, SQLAlchemyModel, get_read_only_fields, get_write_only_fields, create_model_with_optional_fields, create_model_without_read_only_fields, _async_resolve_ids_to_sqlalchemy_objects, convert_sqlalchemy_type_to_pydantic, get_model_fields, get_relationship_target_model, get_sqlalchemy_field_type, is_relationship_field
