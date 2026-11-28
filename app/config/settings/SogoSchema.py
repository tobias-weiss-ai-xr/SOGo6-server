from typing import Any, Callable, Type
from marshmallow import Schema, validates_schema, ValidationError, EXCLUDE

class SogoSchema(Schema):
    """
    Marsmahllow schema used by Sogo for its settings.
    It only adds attributes used to create the dynamic form

    :param subparent: Name of the panel. ex: USER_SOURCE
    :type data: str

    :param dependencies: Use to indicate if a setting is only available if another setting equal a value
                         For example: {"setting2": ("setting1": True)}
                         Means that setting2 is only available if setting1 is True
    :type data: dict[str, tuple[str, Any]]

    :param is_required: If a setting has a dependency and is required, set it here as we can't put "required=True" in the field.
    :type data: set[str]

    :param is_secret: List the settings that are sceret or password. Indicates the UI to not show them.
    :type data: set[str]

    :param is_duplicable: Notify if this schema can have several blocks or is unique
    :type data: bool

    :param is_uid: If the schema is duplicable, set the key/pram which is unique accross all block
    :type data: str

    :param is_needed_by_ui: Tell that this param should be return to UI for /system and /domain/<domain_name>
    :type data: set
    """
    subparent = ""
    dependencies: dict[str, tuple[str, Any]] = {}
    is_required: set[str] = set()
    is_secret: set = set()
    is_duplicable: bool = False
    is_uid: str = ""
    is_needed_by_ui: set = set()

    @validates_schema
    def validate_required_whith_dependency(self, data: dict, **kwargs: dict) -> None:
        """
        Some fields with dependency can't have the attribute 'required=True'
        as they will be expectedly missing in the data if the dependency is not satidfied.
        We check for them here. 

        :param data: data given to the schema
        :type data: dict
        :raises ValidationError: all the errors with the data
        """
        errors = {}
        for field in self.is_required:
            if field not in data:
                dependency, value = self.dependencies[field]
                if dependency in data and data[dependency] == value:
                    errors[field] = [f"Missing required field as {dependency}={value}"]
        if errors:
            raise ValidationError(errors)

def check_data_for_sogo_schemas(data: dict, get_all_schemas: Callable[[], list[Type[SogoSchema]]], inject_defaults: bool = True) -> dict:
    """
    Check data that is a dict that represent several sogo schema.
    Meaning the primary key are the subaprents name of each sogo schema.
    And the value are the parameters defined by the sogo schema.

    get_all_schemas must be a function that will return the list of all the sogo schemas involved

    The function will check that each sogo schema is respected

    inject_defaults=False keeps the result SPARSE: keys absent from the input are
    NOT filled with the schema load_default values (used by update/PATCH paths so
    a partial update cannot stomp stored settings). inject_defaults=True (the
    default) preserves the creation-path behavior of filling defaults.

    :raises: ValidationError()
    """
    updated_data = {}
    schemas = [schema() for schema in get_all_schemas()]
    data = _nest_flat_settings(data, schemas)
    for check_schema in schemas:
        if check_schema.is_duplicable:
            updated_data_dict: dict = {}
            data_dict: dict[str, dict] = data.get(check_schema.subparent, {})
            for data_uid, data_values in data_dict.items():
                updated_value = check_schema.load(data_values, unknown=EXCLUDE, partial=not inject_defaults)
                updated_data_dict[data_uid]=updated_value
            updated_data[check_schema.subparent] = updated_data_dict
        else:
            data_values = data.get(check_schema.subparent, {})
            updated_value = check_schema.load(data_values, unknown=EXCLUDE, partial=not inject_defaults)
            updated_data[check_schema.subparent] = updated_value
    return updated_data


def _nest_flat_settings(data: dict, schemas: list[SogoSchema]) -> dict:
    """Return ``data`` with setting names given at the top level moved into
    their section.

    ``{"SOGO_D_PWD_RECOVERY": True}`` instead of ``{"AUTH_SETTINGS": {...}}``
    used to be dropped without a word - the PATCH answered 200 and changed
    nothing. A name that is neither a section nor a setting, or that lives in
    more than one section, is a validation error.
    """
    sections = {schema.subparent for schema in schemas}
    homes: dict[str, list[str]] = {}
    for schema in schemas:
        for name in schema.fields:
            homes.setdefault(name, []).append(schema.subparent)

    nested = {key: dict(value) if isinstance(value, dict) else value for key, value in data.items()}
    errors: dict[str, list[str]] = {}
    for key, value in data.items():
        if key in sections:
            continue
        home = homes.get(key)
        if not home:
            errors[key] = [
                "Unknown settings section or setting name - nest setting names under "
                "their section, e.g. AUTH_SETTINGS"
            ]
        elif len(home) > 1:
            errors[key] = [
                f"Defined in several sections ({', '.join(sorted(home))}) - nest it under the one to change"
            ]
        else:
            nested.setdefault(home[0], {})[key] = value
    if errors:
        raise ValidationError(errors)
    return nested

