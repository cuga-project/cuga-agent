from pathlib import Path
from loguru import logger
import cuga.config as config
from cuga.backend.activity_tracker.tracker import ActivityTracker
from cuga.backend.cuga_graph.utils.nodes_names import NodeNames
from cuga.configurations.set_from_one_file import parse_markdown_sections

root_dir = Path(__file__).parent.parent.absolute()

# Used when [final_answer] lacks the keys (settings.toml ships the same values).
_DEFAULT_BASE_PATH = "./configurations/instructions"
_DEFAULT_INSTRUCTION_SET = "default"

tracker = ActivityTracker()


class InstructionsManager:
    """Singleton class for managing instructions configuration"""

    _instance = None
    _in_memory_cache = {}

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            cls._instance = super(InstructionsManager, cls).__new__(cls)
        return cls._instance

    def __init__(self):
        # Only initialize once
        if not hasattr(self, '_initialized'):
            self._load_configuration()
            self._setup_key_mappings()
            self._log_initialization_summary()
            self._initialized = True

    def _setup_key_mappings(self):
        """Setup hard-coded key mappings for alternative access"""
        # Hard-coded mapping from alternative names to actual keys
        self._key_mappings = {
            NodeNames.FINAL_ANSWER_AGENT: "answer",
        }

        # You can also create reverse mappings if needed
        self._reverse_mappings = {v: k for k, v in self._key_mappings.items()}

    def _resolve_key(self, key):
        """Resolve a key through the mapping system"""
        # First check if it's a direct key
        if key in self._instructions:
            return key

        # Then check if it's an alternative name
        if key in self._key_mappings:
            mapped_key = self._key_mappings[key]
            if mapped_key in self._instructions:
                return mapped_key
            else:
                logger.warning(f"Mapped key '{mapped_key}' for alias '{key}' not found in instructions")
                return None

        # Key not found in either direct keys or mappings
        return None

    def _load_configuration(self):
        """Reset the per-path file cache; the instruction sources are read from settings when used."""
        self._file_cache: dict[Path, str] = {}

    @property
    def _instructions(self) -> dict[str, dict[str, str]]:
        """Instruction sections, built from ``[final_answer]`` settings on every access.

        Reading the settings here (instead of once at start-up) lets ``reload_settings()``
        change the instruction set for the next load. The plan section has no file.
        """
        return {
            "plan": {"instructions": ""},
            "answer": {"instructions": self._answer_instructions_path()},
        }

    @staticmethod
    def _answer_instructions_path() -> str:
        """``<instructions_base_path>/<instruction_set>/answer.md``, relative to the cuga package."""
        final_answer = config.settings.get("final_answer") or {}
        base_path = str(final_answer.get("instructions_base_path") or _DEFAULT_BASE_PATH)
        instruction_set = str(final_answer.get("instruction_set") or _DEFAULT_INSTRUCTION_SET)
        return f"{base_path.rstrip('/')}/{instruction_set}/answer.md"

    def _log_initialization_summary(self):
        """Log which instruction sources are configured"""
        try:
            logger.success("📋 Instructions configuration loaded successfully")
            logger.info(f"   📁 Answer instructions: {self._answer_instructions_path()}")

            instruction_keys = self.get_all_instruction_keys()
            logger.info(f"   🔑 Instruction sections: {len(instruction_keys)}")

            if self._key_mappings:
                mapping_str = ", ".join([f"{k}→{v}" for k, v in self._key_mappings.items()])
                logger.info(f"   🔗 Key mappings: {mapping_str}")
        except Exception as e:
            logger.error(f"Error generating initialization summary: {e}")

    def _load_file_content(self, file_path):
        """Load file content if it exists, return empty string otherwise"""
        # Handle relative paths starting with ./
        if file_path.startswith("./"):
            file_path = file_path[2:]

        # Paths are relative to the cuga package and must stay inside it.
        full_path = root_dir / file_path

        # Validate that the path is within the package directory for security
        try:
            full_path = full_path.resolve()
            if not full_path.is_relative_to(root_dir.resolve()):
                logger.warning(f"Security warning: Path {file_path} is outside config directory")
                return ""
        except Exception as e:
            logger.error(f"Error resolving path {file_path}: {e}")
            return ""

        if full_path in self._file_cache:
            return self._file_cache[full_path]

        if full_path.exists():
            try:
                with open(full_path, 'r', encoding='utf-8') as f:
                    content = f.read().strip()
            except Exception as e:
                logger.error(f"Error reading file {full_path}: {e}")
                return ""
            self._file_cache[full_path] = content
            return content
        else:
            logger.warning(f"File not found: {full_path}")
            return ""

    def get_instructions(self, key):
        """
        Generic function to get instructions for any key.
        Checks in-memory cache first, then configuration.
        """
        resolved_key = self._resolve_key(key)

        if resolved_key is None:
            logger.warning(f"Key '{key}' not found in instructions or key mappings")
            return ""

        # Check cache with both original and uppercase key
        cache_key = resolved_key.upper() if resolved_key else None
        if cache_key and cache_key in self._in_memory_cache:
            logger.info(f"Loaded '{cache_key}' from in-memory cache.")
            return self._in_memory_cache[cache_key]
        elif resolved_key in self._in_memory_cache:
            logger.info(f"Loaded '{resolved_key}' from in-memory cache.")
            return self._in_memory_cache[resolved_key]

        try:
            # Log if we used a mapping
            if resolved_key != key:
                logger.debug(f"Using key mapping: '{key}' → '{resolved_key}'")

            # Each section's value is a file path relative to the package (empty: no file).
            # File content is cached per path, so a changed instruction set loads its own file;
            # the in-memory cache only holds overrides set at runtime.
            value = self._instructions.get(resolved_key, {}).get('instructions', "")
            return self._load_file_content(value) if value else ""
        except Exception as e:
            logger.error(f"Error getting instructions for key '{key}': {e}")
            return ""

    def set_instructions_from_one_file(self, instructions: str | None = None):
        if not instructions:
            self._in_memory_cache.clear()
            return

        res = parse_markdown_sections(instructions)
        if res.personal_information:
            tracker.pi = res.personal_information
        if res.answer:
            resolved_key = self._resolve_key('answer')
            # Normalize to uppercase to match get_all_instruction_keys() output
            if resolved_key:
                self._in_memory_cache[resolved_key.upper()] = res.answer
        if res.plan:
            resolved_key = self._resolve_key('plan')
            if resolved_key:
                self._in_memory_cache[resolved_key.upper()] = res.plan

    def set_instruction(self, key_name: str, value: str):
        """
        Sets or updates an instruction in the in-memory cache.
        This will override any instruction loaded from configuration.
        """
        resolved_key = self._resolve_key(key_name)
        if resolved_key is None:
            # If key doesn't exist, we can't set it unless we add it to instructions.
            # For this implementation, we will add it to the cache directly.
            resolved_key = key_name
            logger.warning(f"Key '{key_name}' not found in configuration. Adding to in-memory cache only.")

        # Use uppercase key for consistency
        cache_key = resolved_key.upper() if resolved_key else resolved_key
        self._in_memory_cache[cache_key] = value
        logger.info(f"Set instruction for key '{cache_key}' in memory.")

    def get_all_instruction_keys(self):
        """Get all keys that have 'instructions' as a child"""
        instruction_keys = []
        for key, value in self._instructions.items():
            if isinstance(value, dict) and 'instructions' in value:
                instruction_keys.append(key)
        return instruction_keys

    def get_all_available_keys(self):
        """Get all available keys including both direct keys and mapped aliases"""
        direct_keys = self.get_all_instruction_keys()
        mapped_keys = list(self._key_mappings.keys())
        return {'direct_keys': direct_keys, 'mapped_keys': mapped_keys, 'all_keys': direct_keys + mapped_keys}

    def get_all_instructions_formatted(self):
        """Get all instructions formatted as markdown with key-value pairs"""
        instruction_keys = self.get_all_instruction_keys()
        if not instruction_keys:
            logger.warning("No instruction keys found")
            return None

        markdown_sections = []
        for key in sorted(instruction_keys):
            instructions = self.get_instructions(key)
            if instructions.strip():
                # Format as nested bullet points under the key
                formatted_key = key.replace('_', ' ').title()
                # Format instructions content as nested bullets if multi-line
                instruction_lines = instructions.strip().split('\n')
                if len(instruction_lines) > 1:
                    # Multi-line: format each line as nested bullet
                    nested_content = '\n'.join(
                        f"  - {line.strip()}" for line in instruction_lines if line.strip()
                    )
                    section = f"- **{formatted_key}**\n{nested_content}"
                else:
                    # Single line: simple format
                    section = f"- **{formatted_key}**\n  - {instructions.strip()}"
                markdown_sections.append(section)

        # Return None if no sections were added (all values were empty)
        if not markdown_sections:
            logger.warning("No markdown sections found")
            return None
        logger.info(f"All instructions formatted: {markdown_sections}")
        return "\n\n".join(markdown_sections)

    def get_key_mappings(self):
        """Get the current key mappings dictionary"""
        return self._key_mappings.copy()

    def add_key_mapping(self, alias, actual_key):
        """Add a new key mapping at runtime"""
        if actual_key not in self._instructions:
            logger.warning(f"Target key '{actual_key}' does not exist in instructions")
            return False

        self._key_mappings[alias] = actual_key
        logger.info(f"Added key mapping: '{alias}' → '{actual_key}'")
        return True

    def remove_key_mapping(self, alias):
        """Remove a key mapping"""
        if alias in self._key_mappings:
            removed_key = self._key_mappings.pop(alias)
            logger.info(f"Removed key mapping: '{alias}' → '{removed_key}'")
            return True
        else:
            logger.warning(f"Key mapping '{alias}' not found")
            return False

    def reload_configuration(self):
        """Manually reload configuration if needed"""
        logger.info("🔄 Reloading instructions configuration...")
        self._load_configuration()
        self._setup_key_mappings()  # Reload mappings as well
        self._log_initialization_summary()
        logger.success("✅ Configuration reloaded successfully")

    @property
    def raw_instructions(self):
        """The instruction sections, built from the current settings"""
        return self._instructions

    @property
    def key_mappings(self):
        """Access to the key mappings dictionary"""
        return self._key_mappings.copy()


# Convenience functions for backward compatibility
def get_instructions_manager():
    """Get the singleton instance"""
    return InstructionsManager()


def get_instructions(key):
    """Get instructions for a key using the singleton"""
    return get_instructions_manager().get_instructions(key)


def get_all_instruction_keys():
    """Get all instruction keys using the singleton"""
    return get_instructions_manager().get_all_instruction_keys()


def get_all_available_keys():
    """Get all available keys including mapped aliases"""
    return get_instructions_manager().get_all_available_keys()


def add_key_mapping(alias, actual_key):
    """Add a new key mapping"""
    return get_instructions_manager().add_key_mapping(alias, actual_key)


def get_all_instructions_formatted():
    """Get all instructions formatted as markdown"""
    return get_instructions_manager().get_all_instructions_formatted()
