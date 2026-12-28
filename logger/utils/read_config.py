#!/usr/bin/env python3
"""Utilities for reading/processing JSON data.
"""
import copy
import os
import glob
import logging
import re
import json
from typing import Dict, List, Any, Optional, Union

try:
    import yaml
except ModuleNotFoundError:
    pass


###############################################################################
def read_config(file_path: str,
                errors: Optional[List[str]] = None,
                files_read: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Read a YAML configuration file.

    Args:
        file_path: Path to the YAML configuration file
        errors: Optional list to collect errors into. An error reading or
                parsing the file is always logged, and an empty dict is
                returned. When this list is provided, the error message is
                also appended to it, so that the caller can tell a file
                that could not be read from one that is empty, and can
                report why.
        files_read: Optional list to record files into. When provided, the
                absolute path of the file is appended to it if it was opened
                and read. Used to record exactly which files a configuration
                was built from (see server/config_snapshot.py).

    Returns:
        Dictionary containing the YAML content or empty dict on error
    """
    try:
        # Load the YAML file
        with open(file_path, 'r') as file:
            file_content = file.read()
        if files_read is not None:
            files_read.append(os.path.abspath(file_path))
        return parse(file_content, file_path, errors=errors)

    except FileNotFoundError:
        _report_error(f'YAML file not found: "{file_path}"', errors)
        return {}
    except Exception as e:
        _report_error(f'Error reading file "{file_path}": {str(e)}', errors)
        return {}


###################
def _report_error(message: str, errors: Optional[List[str]] = None):
    """Log an error and, if we've been given a list to collect errors
    into, append it to that as well."""
    logging.error(message)
    if errors is not None:
        errors.append(message)


###################
def parse(content: str, file_path: str = None,
          errors: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Parse YAML content and process includes.

    Args:
        content: The YAML content as a string
        file_path: The original file path (for error reporting)
        errors: Optional list to collect errors into; see read_config()

    Returns:
        Dictionary containing the merged YAML content or empty dict on error
    """
    try:
        # Parse the YAML content
        try:
            data = yaml.load(content, Loader=yaml.FullLoader)
        except AttributeError:
            # If they've got an older yaml, it may not have FullLoader)
            data = yaml.load(content)
        # Handle empty file
        if data is None:
            return {}
        return data

    except yaml.YAMLError as e:
        _report_error(f'Invalid YAML syntax in "{file_path}": {str(e)}', errors)
        return {}
    except Exception as e:
        _report_error(f'Error parsing YAML in "{file_path}": {str(e)}', errors)
        return {}


###################
def expand_cruise_definition(input_dict, errors: Optional[List[str]] = None,
                             files_read: Optional[List[str]] = None):
    """
    Expand a configuration dictionary with loggers and configs structure.

    Args:
        input_dict: The configuration dictionary to expand.
        errors: Optional list to collect non-fatal errors into. When provided,
                per-item errors (bad template reference, missing config, etc.)
                are appended and processing continues so all errors are
                surfaced at once. Fatal structural errors (missing 'loggers'
                key, etc.) still raise ValueError regardless. Errors
                reading or parsing an included file are also appended.
        files_read: Optional list into which the absolute path of each
                included file read is appended; see read_config().
    """
    # First handle includes to get all templates loaded
    result = expand_includes(input_dict, errors=errors, files_read=files_read)

    # Process both logger and config templates
    result = expand_templates(result, errors=errors)

    # Now do the global variable substitution
    global_variables = result.get('variables', {})
    result = substitute_variables(result, global_variables)

    # Continue with the rest of the process
    result = expand_logger_definitions(result, errors=errors)
    result = expand_modes(result, errors=errors)

    # Each config belongs to one logger (#758), and has only keys the
    # Listener accepts (#851)
    for problem in check_one_logger_per_config(result) + check_config_keys(result):
        if errors is None:
            raise ValueError(problem)
        _report_error(problem, errors)

    unmatched_vars = find_unmatched_variables(result)
    if unmatched_vars:
        logging.error(f'Unexpanded variables found: '
                      f'{", ".join(unmatched_vars)}')

    return result


###################
def expand_wildcards(include_pattern: str, base_dir: str) -> List[str]:
    """
    Expand a potentially wildcard-containing path to a list of matching files.

    Args:
        include_pattern: Pattern that may contain wildcards (e.g., "*.yaml")
        base_dir: Base directory to resolve the pattern from

    Returns:
        List of matching file paths
    """
    # Resolve relative paths
    if not os.path.isabs(include_pattern):
        full_pattern = os.path.normpath(os.path.join(base_dir,
                                                     include_pattern))
    else:
        full_pattern = include_pattern

    # Use glob to expand the pattern
    matching_files = glob.glob(full_pattern)

    if not matching_files:
        logging.warning(f'No files found matching pattern: "{include_pattern}"')

    return matching_files


###################
def expand_includes(input_dict: dict,
                    errors: Optional[List[str]] = None,
                    files_read: Optional[List[str]] = None,
                    _including: frozenset = frozenset()) -> Dict[str, Any]:
    """
    Recursively process any included YAML files and merge them into the top
    level. An included file's own includes are expanded too, so a file may
    consist of nothing but includes (as logger/devices/NMEA_0183.yaml does).
    Nested includes are resolved like top-level ones: relative to the project
    directory, unless the included file sets its own 'includes_base_dir'.

    Args:
        input_dict (dict): The input dictionary optionally containing
                           'includes' and 'includes_base_dir' keys.
        errors: Optional list to collect errors reading or parsing the
                included files into; see read_config()
        files_read: Optional list to record the included files read into;
                see read_config()
        _including: Absolute paths of the files whose includes are being
                expanded, to detect a file that includes itself. Internal.

    Returns:
        Dictionary containing the merged YAML content or empty dict on error

    Raises:
        ValueError: If any included files are not found.
    """

    # Default base_dir is top level project directory
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))

    # If they've got an 'includes_base_dir' key in the file, use that.
    includes_base_dir = input_dict.get('includes_base_dir')
    if includes_base_dir is not None:
        if not isinstance(includes_base_dir, str):
            logging.error(f'Key "includes_base_dir" must be a dir path str; '
                          f'found: {includes_base_dir}. Ignoring.')
        else:
            base_dir = includes_base_dir

    # Handle includes if present
    if 'includes' in input_dict and isinstance(input_dict['includes'], list):
        included_data = {}

        # Process each included file or pattern
        for include_pattern in input_dict['includes']:
            # Expand wildcards to get list of matching files
            if isinstance(include_pattern, str):
                include_pattern = include_pattern.strip()
            matching_files = expand_wildcards(include_pattern, base_dir)

            # Process each matching file
            for include_path in matching_files:
                file_path = os.path.join(base_dir, include_path)
                abs_path = os.path.abspath(file_path)
                if abs_path in _including:
                    _report_error(f'Include cycle: "{file_path}" includes itself, '
                                  'directly or through other files; skipping it.',
                                  errors)
                    continue

                # Load the included file, and expand its own includes
                included_content = read_config(file_path, errors=errors,
                                               files_read=files_read)
                included_content = expand_includes(
                    included_content, errors=errors, files_read=files_read,
                    _including=_including | {abs_path})

                # Merge with current data
                included_data = deep_merge(included_data, included_content)

        # Remove the includes key before merging
        includes_value = input_dict.pop('includes')

        # Merge the original data on top of the included data
        result = deep_merge(included_data, input_dict)

        # Restore the includes key if needed
        input_dict['includes'] = includes_value

        return result

    return input_dict


def deep_merge(base: Dict[str, Any],
               overlay: Dict[str, Any]) -> Dict[str, Any]:
    """
    Deeply merge two dictionaries with special handling for different value
    types:
    - Scalar values: overwrite
    - Lists: append
    - Dictionaries: recursively merge

    Args:
        base: Base dictionary to merge into
        overlay: Dictionary to merge on top of base

    Returns:
        Merged dictionary
    """
    result = base.copy()

    for key, value in overlay.items():
        if key in result:
            # If both values are dictionaries, merge them recursively
            if isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = deep_merge(result[key], value)

            # If both values are lists, append them
            elif isinstance(result[key], list) and isinstance(value, list):
                result[key] = result[key] + value

            # Otherwise overwrite (handles scalar case)
            else:
                result[key] = value
        else:
            # Key doesn't exist in result, just add it
            result[key] = value

    return result


###################
def expand_templates(
    cruise_definition: Dict[str, Dict[str, Any]],
    errors: Optional[List[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Process a complete configuration dictionary with templates.
    Handles both logger_templates and config_templates.

    Args:
        cruise_definition: Dictionary containing 'logger_templates',
                           'config_templates', 'loggers', and optionally
                           'variables' as top-level keys

    Returns:
        Dictionary with fully processed logger and config configurations
    """
    # Extract components from the configuration dictionary
    logger_templates = cruise_definition.get('logger_templates', {})
    config_templates = cruise_definition.get('config_templates', {})
    global_variables = cruise_definition.get('variables', {})

    # FIRST PHASE: Process logger templates
    for logger_name, logger_def in cruise_definition.get('loggers', {}).items():  # noqa E501
        if not isinstance(logger_def, dict):
            msg = f'Malformed logger definition for {logger_name}; should be dict.'
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)

        # Skip loggers that don't use logger_templates
        template_name = logger_def.get('logger_template')
        if not template_name:
            continue

        # Copy global variables so we can modify them
        effective_variables = copy.deepcopy(global_variables)
        effective_variables['logger'] = logger_name

        # Override with logger-specific variables
        logger_variables = logger_def.get('variables', {})
        effective_variables.update(logger_variables)

        # Get the template
        template = logger_templates.get(template_name)
        if not template:
            msg = f"Template '{template_name}' not found in logger_templates"
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)

        # Overlay the template on the existing logger definition,
        # overwriting configs, etc.
        merged_def = copy.deepcopy(template)
        for key, value in logger_def.items():
            if key not in ['logger_template', 'variables']:
                merged_def[key] = value

        # Substitute variables
        try:
            processed_definition = substitute_variables(merged_def,
                                                        effective_variables)
        except ValueError as e:
            logging.error(f"Error processing logger '{logger_name}': {e}")
            if errors is not None:
                errors.append(str(e))
                continue
            raise

        # Clean up things that aren't needed
        if 'variables' in processed_definition:
            del processed_definition['variables']
        if 'logger_template' in processed_definition:
            del processed_definition['logger_template']

        # Store the processed definition
        cruise_definition['loggers'][logger_name] = processed_definition

    # SECOND PHASE: Process config templates
    for logger_name, logger_def in cruise_definition.get('loggers', {}).items():  # noqa E501
        if not isinstance(logger_def, dict):
            continue

        # Process configs within this logger
        if 'configs' not in logger_def or not isinstance(logger_def['configs'], dict):  # noqa E501
            continue

        for config_name, config_def in logger_def['configs'].items():
            if not isinstance(config_def, dict):
                continue

            # Skip if no config_template is specified
            if 'config_template' not in config_def:
                continue

            # Get template name and the template itself
            template_name = config_def.get('config_template')
            template = config_templates.get(template_name)
            if not template:
                msg = f"Template '{template_name}' not found in config_templates"
                if errors is not None:
                    errors.append(msg)
                    continue
                raise ValueError(msg)

            # Setup effective variables by merging global, logger, and config
            # variables
            effective_variables = copy.deepcopy(global_variables)
            effective_variables['logger'] = logger_name

            # Add logger-specific variables
            if 'variables' in logger_def and isinstance(logger_def['variables'], dict):  # noqa E501
                effective_variables.update(logger_def['variables'])

            # Add config-specific variables
            if 'variables' in config_def and isinstance(config_def['variables'], dict):  # noqa E501
                effective_variables.update(config_def['variables'])

            # Create a new config by copying the template
            merged_config = copy.deepcopy(template)

            # Check for missing variables before substitution and use global
            # values
            unmatched = find_unmatched_variables(merged_config)
            for var in unmatched:
                # Extract the variable name from the <<var>> format
                var_name = var.strip('<>')
                # If it's missing from the effective variables but exists
                # in globals, use the global value
                if var_name not in effective_variables and var_name in global_variables:  # noqa E501
                    logging.info(
                        f"Using global value for '{var_name}' in config "
                        f"'{config_name}' for logger '{logger_name}'")
                    effective_variables[var_name] = global_variables[var_name]

            # Apply variable substitution to the config
            try:
                processed_config = substitute_variables(merged_config,
                                                        effective_variables)
            except ValueError as e:
                missing_var = str(e).split("'")[1] if "Variable '" in str(e) else "unknown"  # noqa E501
                logging.error(f"Missing variable '{missing_var}' "
                              f"in config '{config_name}' for "
                              f"logger '{logger_name}'")
                logging.error(f"Available variables: "
                              f"{', '.join(sorted(effective_variables.keys()))}")  # noqa E501
                if errors is not None:
                    errors.append(str(e))
                    continue
                raise

            # Merge any extra non-template keys from the original config
            for key, value in config_def.items():
                if key not in ['config_template', 'variables']:
                    processed_config[key] = value

            # Update the config definition with the processed config
            logger_def['configs'][config_name] = processed_config

    # Clean up template definitions
    if 'variables' in cruise_definition:
        del cruise_definition['variables']
    if 'logger_templates' in cruise_definition:
        del cruise_definition['logger_templates']
    if 'config_templates' in cruise_definition:
        del cruise_definition['config_templates']

    # Apply global variables substitution
    cruise_definition = substitute_variables(cruise_definition,
                                             global_variables)

    return cruise_definition


# Define recursive ConfigValue type
ConfigValue = Union[Dict[str, Any], List[Any], str, int, float, bool, None]


def substitute_variables(config: ConfigValue,
                         variables: Dict[str, Any]) -> ConfigValue:
    """
    Recursively substitute template variables in a configuration dictionary.

    Args:
        config: Dictionary or list containing template variables
        variables: Dictionary of variable names and their values

    Returns:
        Configuration with all variables substituted

    Recursively substitute template variables in a configuration structure.

    Supports:
      - <<var>>                → replaces with variable value
      - <<var|default>>        → uses default if var missing
      - nested defaults        → <<var|<<fallback|default>>>>
      - type conversion        → <<timeout|10>> → int(10)
      - pass-through unresolved placeholders
    """

    def _convert_type(value: str) -> Any:
        """
        Convert a string default value to a native Python type when possible.
        """
        value = value.strip()

        # Try to parse JSON literals (true/false/null/numbers)
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass

        try:
            return int(value)
        except ValueError:
            try:
                return float(value)
            except ValueError:
                return value

    def _split_placeholder(expr: str):
        """
        Split a placeholder expression into its variable name and optional
        default.

        Example expr values:
            "var"
            "var|default"
            "var|<<fallback|default>>"

        Returns a tuple containing the variable name and default value (or
        None):
            (var_name, default_expr_or_None)

        The split on the '|' character only occurs at the top level (depth == 0).
        Any '|' characters inside nested placeholders delimited by '<<' and '>>'
        are ignored. Nesting depth is tracked by counting occurrences of '<<' and
        '>>' while scanning the string from left to right.

        Examples:
            _split_placeholder("timeout|10")
                -> ("timeout", "10")

            _split_placeholder("a|<<b|c>>")
                -> ("a", "<<b|c>>")

            _split_placeholder("a")
                -> ("a", None)
        """
        depth, i = 0, 0
        while i < len(expr):
            if expr[i:i+2] == '<<':
                depth += 1
                i += 2
                continue
            if expr[i:i+2] == '>>':
                depth -= 1
                i += 2
                continue
            if expr[i] == '|' and depth == 0:
                return expr[:i], expr[i+1:]
            i += 1

        return expr, None

    def _resolve_variable(expr: str):
        """
        Resolve a single placeholder expression to its final value.

        Given the inner contents of a placeholder (the text between << and >>),
        this function:

          1. Splits the expression into a variable name and optional default
             using `_split_placeholder`, supporting nested defaults.
          2. If the variable name exists in `variables`, returns its value.
          3. If the variable does not exists and a default expression is
             present, recursively resolves the default expr via
             `substitute_variables`, allowing chains such as: <<a|<<b|10>>>>
          4. Applies type conversion to string defaults
             (e.g. "10" → 10, "true" → True).
          5. If variable does not exist and no a default can be resolved,
             returns the original placeholder in pass-through form
             (e.g. "<<a>>").

        Args:
            expr: The inner contents of a placeholder (without the outer << >>).

        Returns:
            The resolved value in its native Python type (int, float, bool,
            None, str, etc.) or the original placeholder string.
        """

        name, default_expr = _split_placeholder(expr)
        if name in variables:
            return variables[name]

        if default_expr is not None:
            resolved = substitute_variables(default_expr, variables)
            return _convert_type(resolved) if isinstance(resolved, str) else resolved

        return f"<<{name}>>"

    def _walk_string(expr: str) -> str:
        """
        Scan the expression and replace variable syntax with actual variable
        values.

        For each complete variable syntax found, the inner expression is
        resolved via `_resolve_variable`, and the resolved value is inserted
        into the output.

        Args:
            expr: Input string possibly containing one or more <<...>> placeholders.

        Returns:
            A new string with all placeholders expanded and substituted.
        """
        out, i = [], 0
        while i < len(expr):
            if expr[i:i+2] == '<<':
                depth, j = 1, i + 2
                while j < len(expr) and depth:
                    if expr[j:j+2] == '<<':
                        depth += 1
                        j += 2
                    elif expr[j:j+2] == '>>':
                        depth -= 1
                        j += 2
                    else:
                        j += 1
                if depth != 0:  # verify there was a closing >>
                    raise ValueError(f"Malformed variable syntax '{expr[i:]}'")
                out.append(str(_resolve_variable(expr[i+2:j-2])))
                i = j
            else:
                out.append(expr[i])
                i += 1
        return ''.join(out)

    if isinstance(config, dict):
        return {substitute_variables(k, variables): substitute_variables(v, variables)
                for k, v in config.items()}

    if isinstance(config, list):
        return [substitute_variables(v, variables) for v in config]

    if isinstance(config, str):
        # Check whether the entire string is a single top-level placeholder.
        # We track nesting depth so that a string like
        # "<<file_root>>/<<logger>>/raw/<<cruise>>_<<logger>>" is NOT treated
        # as a single placeholder (the first ">>" closes at position 12, not
        # at the end of the string).
        if config.startswith("<<"):
            depth, i = 1, 2
            while i < len(config) and depth:
                if config[i:i+2] == '<<':
                    depth += 1
                    i += 2
                elif config[i:i+2] == '>>':
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth == 0 and i == len(config):
                # The whole string is one placeholder — resolve with type
                # preservation (so e.g. <<baud_rate>> can return an int).
                return _resolve_variable(config[2:i-2])
        return _walk_string(config)

    return config


###################
def expand_logger_definitions(input_dict, errors: Optional[List[str]] = None):
    """
    Expand a configuration dictionary with loggers and configs structure.

    This function processes a dictionary with a 'loggers' key (required) and
    an optional 'configs' key. It extracts config dictionaries from each logger
    and moves them to the top level 'configs' section, replacing them with a
    list of references.

    Args:
        input_dict (dict): The input dictionary containing 'loggers' and
                           optionally 'configs' keys.

    Returns:
        dict: A new dictionary with expanded configuration structure.

    Raises:
        ValueError: If the 'loggers' key is missing or if referenced configs
                    are missing.

    ###This code is to support flexibility in defining cruise configurations.###

    In the past, the "loggers" section of a cruise definition only allowed
    declaring the names of each configuration associated with a logger. The
    actual definition of each configuration had to be placed in a following
    top-level "configs" section.

    For example:

    loggers:
     PCOD:
       configs:
       - PCOD-off
       - PCOD-net
       - PCOD-net+file
     cwnc:
       ...

    configs:
      PCOD-off: {}
      PCOD-net:
        readers:
          key1: value1
        writers:
          key2: value2
      PCOD-net+file:
        readers:
          key1: value1
        writers:
          key2: value2

    The old declaration-followed-by-definition method still works, but now, if
    desired, the relevant configs may instead be defined within the logger
    definition itself.

    For example:

    loggers:
     PCOD:
       configs:
         'off': {}
         net:
           readers:
             key1: value1
           writers:
             key2: value2
         net+file:
           readers:
             key1: value1
           writers:
             key2: value2

    In this case, the config names will have the logger name prepended
    (e.g. 'off' becomes PCOD-off, net becomes PCOD-net, etc.)

    Note that both methods may be used in a single cruise definition, though
    for clarity, this is not advised.
    """
    # Validate input
    if 'loggers' not in input_dict:
        raise ValueError("Input dictionary must have a 'loggers' key")

    # Create a new dictionary to avoid modifying the input
    result = copy.deepcopy(input_dict)

    # Ensure configs key exists in the result
    if 'configs' not in result:
        result['configs'] = {}

    # Process each logger
    for logger_name, logger_data in input_dict['loggers'].items():
        # Skip if no configs key in this logger
        if 'configs' not in logger_data:
            continue

        # Get the configs for this logger
        logger_configs = logger_data['configs']

        # Handle the case where configs is a list of strings
        if isinstance(logger_configs, list):
            # Verify each referenced config exists in top-level configs
            for config_name in logger_configs:
                if config_name not in result['configs']:
                    msg = f"Referenced config '{config_name}' not found in top-level configs"
                    if errors is not None:
                        errors.append(msg)
                        continue
                    raise ValueError(msg)

        # Handle the case where configs is a dictionary of dictionaries
        elif isinstance(logger_configs, dict):
            # Create a new config list for this logger
            new_config_list = []

            # Process each config in this logger
            for config_key, config_value in logger_configs.items():
                # Generate the new config name
                config_name = f"{logger_name}-{config_key}"

                # Add to the config list
                new_config_list.append(config_name)

                # Check for potential overwrites in the top-level configs
                if config_name in result['configs']:
                    print(f"Warning: Overwriting existing config "
                          f"'{config_name}' in top-level configs")

                # Add the config to the top-level configs
                result['configs'][config_name] = config_value

            # Replace the logger's configs dict with the list of config names
            result['loggers'][logger_name]['configs'] = new_config_list

    return result


###################
def check_one_logger_per_config(definition) -> List[str]:
    """Each config belongs to exactly one logger: the one that lists it
    (#758). Return a message for each config listed by more than one logger,
    and for each mode that gives a logger a config it doesn't list, or names
    a logger that isn't defined.

    Config names are global, so the format itself doesn't stop two loggers
    listing the same one, but everything downstream assumes they don't: a
    list-form mode gives a config to the first logger that lists it, the
    Django backend keys each config by its logger, and two loggers running
    one config would be two loggers opening the same port. Expects an
    expanded definition: loggers' configs as lists of names, modes as
    {logger: config} dicts.
    """
    problems = []
    loggers = definition.get('loggers') or {}
    owners = {}  # config name -> the loggers that list it
    for logger_name, logger_def in loggers.items():
        for config_name in (logger_def or {}).get('configs') or []:
            owners.setdefault(config_name, []).append(logger_name)

    for config_name, listed_by in owners.items():
        if len(listed_by) > 1:
            suggested = ', '.join(f'{logger}-{config_name}' for logger in listed_by)
            problems.append(f"Config '{config_name}' is listed by loggers "
                            f"{', '.join(listed_by)}: each config may belong to "
                            f"only one logger (name them e.g. {suggested})")

    for mode_name, mode_configs in (definition.get('modes') or {}).items():
        if not isinstance(mode_configs, dict):
            continue
        for logger_name, config_name in mode_configs.items():
            if logger_name not in loggers:
                problems.append(f"Mode '{mode_name}' names a logger '{logger_name}' "
                                f"that isn't defined")
                continue
            if config_name in ((loggers[logger_name] or {}).get('configs') or []):
                continue
            if config_name not in (definition.get('configs') or {}):
                continue  # doesn't exist at all: expand_modes reports that
            listed_by = owners.get(config_name, [])
            whose = (f"belongs to logger '{listed_by[0]}'" if len(listed_by) == 1
                     else "isn't among its configs")
            problems.append(f"Mode '{mode_name}' gives logger '{logger_name}' the "
                            f"config '{config_name}', which {whose}")
    return problems


###################
def check_config_keys(definition) -> List[str]:
    """Return a message for each config in an expanded cruise definition
    with a top-level key the Listener would refuse, e.g. 'writer' for
    'writers' (#851). Without this, the definition loads and the mistake
    only shows when the logger starts and fails. Deprecated keys, which the
    Listener drops, are logged as warnings rather than refused.
    """
    # Imported here: listener.py's imports lead back to code that uses
    # this module
    from logger.listener.listener import CONFIG_KEYS, DEPRECATED_CONFIG_KEYS

    owners = {}  # config name -> the logger that lists it
    for logger_name, logger_def in (definition.get('loggers') or {}).items():
        for config_name in (logger_def or {}).get('configs') or []:
            owners.setdefault(config_name, logger_name)

    problems = []
    for config_name, config in (definition.get('configs') or {}).items():
        if not isinstance(config, dict):
            continue
        whose = f" (logger '{owners[config_name]}')" if config_name in owners else ''
        for key in config:
            if key in CONFIG_KEYS:
                continue
            if key in DEPRECATED_CONFIG_KEYS:
                logging.warning(f"Config '{config_name}'{whose}: '{key}' is "
                                f"deprecated and ignored")
                continue
            problems.append(f"Config '{config_name}'{whose}: unknown key '{key}'; "
                            f"valid keys are {', '.join(sorted(CONFIG_KEYS))}")
    return problems


###################
def expand_modes(input_dict, errors: Optional[List[str]] = None):
    """
    Expand or infer the modes section of a cruise definition dict.

    This function processes a dictionary with a 'loggers' key (required) and
    an optional 'configs' key. It extracts config dictionaries from each
    logger and moves them to the top level 'configs' section, replacing them
    with a list of references.

    Args:
        input_dict (dict): The input dictionary (possibly) containing 'modes'
                           and 'configs' keys.

    Returns:
        dict: A new dictionary with expanded configuration structure.

    Raises:
        ValueError: If the 'configs' key is missing or if referenced configs
                    are missing.

    ### This code is to support flexibility in defining cruise configurations.

    In the past, cruise modes were required to be dicts mapping a logger name
    to config. We can infer that dict from a simple list of configs.
    """
    # Validate input
    if 'loggers' not in input_dict:
        raise ValueError("Cruise definition missing loggers?!?")
    if 'configs' not in input_dict:
        raise ValueError("Cruise definition missing configs?!?")

    # No modes defined (or an empty 'modes' declaration)? Create a default one
    modes = input_dict.get('modes')
    if not modes:
        logging.warning('No "modes" section found. Generating default mode.')
        return generate_default_mode(input_dict, errors=errors)

    # 'modes' is there. Is it a dict?
    if not isinstance(modes, dict):
        raise ValueError(f"'modes' definition must be a dict of modes. "
                         f"Found {type(modes)}")

    # This is the copy we're going to modify and return
    result = copy.deepcopy(input_dict)

    loggers = input_dict.get('loggers')
    for mode_name, mode_configs in input_dict.get('modes').items():
        # Mode is already in expanded dict form: validate referenced configs exist
        if isinstance(mode_configs, dict):
            top_level_configs = input_dict.get('configs', {})
            for logger_name, config_name in mode_configs.items():
                if config_name not in top_level_configs:
                    msg = (f"Config '{config_name}' for logger '{logger_name}' "
                           f"in mode '{mode_name}' not found in top-level configs")
                    if errors is not None:
                        errors.append(msg)
                    else:
                        raise ValueError(msg)
            continue

        if not isinstance(mode_configs, list):
            msg = f"Mode {mode_name} must be either dict or list; found {type(mode_configs)}"
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)

        # If here, we've got a list of configs that should be run in this mode.
        # Figure out which loggers they belong to and expand into the normal
        # dict form.
        mode_dict = {}
        for config_name in mode_configs:
            # Look through loggers for this config_name
            found = False
            for logger_name, logger_def in loggers.items():
                logger_configs = logger_def.get('configs')
                if not logger_configs:
                    msg = f"Logger {logger_name} has no configs!"
                    if errors is not None:
                        errors.append(msg)
                        continue
                    raise ValueError(msg)
                if config_name in logger_configs:
                    mode_dict[logger_name] = config_name
                    found = True
                    break
            if not found:
                msg = f"No logger found for {config_name} in mode {mode_name}"
                if errors is not None:
                    errors.append(msg)
                    continue
                raise ValueError(msg)

        # Now confirm that each logger has had a config defined
        for logger_name in loggers:
            if logger_name not in mode_dict:
                msg = f"No config defined for {logger_name} in mode {mode_name}"
                if errors is not None:
                    errors.append(msg)
                else:
                    raise ValueError(msg)

        # Replace the config list with newly-created config dict
        result['modes'][mode_name] = mode_dict

    # Is there a default mode defined? If not, pick the first one in the
    # dict and define it as the default.
    if 'default_mode' not in result:
        first_mode = next(iter(result.get('modes')))
        result['default_mode'] = first_mode

    return result


###################
def generate_default_mode(input_dict, errors: Optional[List[str]] = None):
    """
    If no 'modes' section is present in input_dict, create one that has a
    single mode, named 'default', using the first config defined for each
    logger.

    Args:
        input_dict (dict): The input dictionary containing 'loggers' and
                           optionally 'configs' keys.

    Returns:
        dict: A new dictionary with modes and default_mode keys.

    Raises:
        ValueError: If the 'loggers' key is missing or if referenced configs
                    are missing.
    """

    # Now it's time to check up on modes - do we actually have a modes key?
    if 'modes' in input_dict:
        return input_dict

    # If not, create one.
    # Create a new dictionary to avoid modifying the input
    result = copy.deepcopy(input_dict)
    default_mode = {}

    for logger_name, logger_data in input_dict['loggers'].items():
        # Skip if no configs key in this logger
        if 'configs' not in logger_data:
            msg = f"Logger {logger_name} has no configs"
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)
        # Get the configs for this logger
        logger_configs = logger_data['configs']

        # Handle the case where configs is a list of strings
        if not isinstance(logger_configs, list) or not len(logger_configs):
            msg = (f"Logger {logger_name} config list is not a list? "
                   f"Found type {type(logger_configs)}: {logger_configs}")
            if errors is not None:
                errors.append(msg)
                continue
            raise ValueError(msg)
        default_mode[logger_name] = logger_configs[0]
    result['modes'] = {'default': default_mode}
    result['default_mode'] = 'default'

    return result


##############################################################################
def find_unmatched_variables(data: Union[Dict, List, str, Any]) -> List[str]:
    """
    Recursively searches through a nested data structure (dicts, lists,
    strings) and finds all variables that begin with "<<" and end with ">>",
    returning them with the brackets intact. These typically represent template
    variables.

    Args:
        data: A dict, list, string, or other value to search through

    Returns:
        List of extracted strings with "<<" and ">>" included
    """
    results = []

    if isinstance(data, dict):
        # Search through dictionary keys and values
        for key, value in data.items():
            # Check if key is a string that might contain bracketed strings
            if isinstance(key, str):
                results.extend(_extract_from_string(key))

            # Recursively check the value
            results.extend(find_unmatched_variables(value))

    elif isinstance(data, list):
        # Search through list elements
        for item in data:
            results.extend(find_unmatched_variables(item))

    elif isinstance(data, str):
        # Search within the string
        results.extend(_extract_from_string(data))

    # Return unique results (no duplicates)
    return list(set(results))


def _extract_from_string(text: str) -> List[str]:
    """
    Helper function to extract all "<<...>>" patterns from a string

    Args:
        text: String to search within

    Returns:
        List of extracted strings with the brackets included
    """
    pattern = r"(<<[^<]*>>)"
    matches = re.findall(pattern, text)
    return matches


##############################################################################
def load_definitions(definition_path, files_read: Optional[List[str]] = None):
    """
    Load and merge device definitions from YAML files.

    This is a shared utility used by RegexParser and RecordParser to load
    device and device_type definitions from YAML configuration files.

    Supports both the new structured format and the legacy format:

    New format:
        devices:
          device_name:
            device_type: SomeType
        device_types:
          SomeType:
            format: ...

    Legacy format (deprecated):
        device_name:
          category: device
          device_type: SomeType
        SomeType:
          category: device_type
          format: ...

    Args:
        definition_path: Comma-separated glob patterns for definition files.
                        Example: 'local/devices/*.yaml,contrib/devices/*.yaml'
        files_read: Optional list to record each definition file read, and
                        any file it includes, into; see read_config().

    Returns:
        Dict with structure:
        {
            'devices': {device_name: device_def, ...},
            'device_types': {type_name: type_def, ...}
        }

        Returns empty structure if definition_path is None or no files found.
    """
    definitions = {'devices': {}, 'device_types': {}}

    if not definition_path:
        return definitions

    def_files = []
    for path_glob in definition_path.split(','):
        matched = glob.glob(path_glob.strip())
        if not matched:
            logging.debug('No files match definition path "%s"', path_glob.strip())
        def_files.extend(matched)

    if not def_files:
        return definitions

    for filename in def_files:
        file_defs = read_config(filename, files_read=files_read)
        file_defs = expand_includes(file_defs, files_read=files_read)

        for key, val in file_defs.items():
            # New format: 'devices' key contains dict of device definitions
            if key == 'devices':
                if not isinstance(val, dict):
                    logging.error('"devices" value in file %s must be dict. '
                                  'Found type "%s"', filename, type(val))
                    continue
                for name, defn in val.items():
                    if name in definitions['devices']:
                        logging.warning('Duplicate device definition "%s" in %s',
                                        name, filename)
                    definitions['devices'][name] = defn

            # New format: 'device_types' key contains dict of device type definitions
            elif key == 'device_types':
                if not isinstance(val, dict):
                    logging.error('"device_types" value in file %s must be dict. '
                                  'Found type "%s"', filename, type(val))
                    continue
                for name, defn in val.items():
                    if name in definitions['device_types']:
                        logging.warning('Duplicate device_type definition "%s" in %s',
                                        name, filename)
                    definitions['device_types'][name] = defn

            # Skip 'includes' - already handled by expand_includes
            elif key == 'includes':
                pass

            # Legacy format: top-level key with 'category' field
            elif isinstance(val, dict) and 'category' in val:
                category = val.get('category')
                if category == 'device':
                    if key in definitions['devices']:
                        logging.warning('Duplicate device definition "%s" in %s',
                                        key, filename)
                    definitions['devices'][key] = val
                elif category == 'device_type':
                    if key in definitions['device_types']:
                        logging.warning('Duplicate device_type definition "%s" in %s',
                                        key, filename)
                    definitions['device_types'][key] = val
                else:
                    logging.warning('Top-level definition "%s" in file %s has '
                                    'unrecognized category "%s" - ignoring',
                                    key, filename, category)

            # Unknown top-level key
            else:
                logging.debug('Ignoring unknown top-level key "%s" in %s', key, filename)

    return definitions


##############################################################################
##############################################################################
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('-v', '--verbosity', dest='verbosity', default=0,
                        action='count', help='Increase output verbosity')
    parser.add_argument('filename', type=str, help='Input file to process')
    args = parser.parse_args()

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    args.verbosity = min(args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[args.verbosity])

    config = read_config(args.filename)
    config = expand_cruise_definition(config)

    print(yaml.dump(config, sort_keys=False))
