#!/usr/bin/env python3
"""
MCP Server for Java Compilation.

This server provides tools to compile Java source files using javac,
supporting large home directories with 100k+ classes by using classpath files.
"""

import subprocess
import tempfile
import os
import json
from pathlib import Path
from typing import Optional, List
from pydantic import BaseModel, Field, field_validator, ConfigDict
from mcp.server.fastmcp import FastMCP

# Initialize the MCP server
mcp = FastMCP("java_compiler_mcp")

# Cache for scanned classpaths (path -> list of entries)
_classpath_cache = {}


class CompileInput(BaseModel):
    """Input model for Java compilation."""
    model_config = ConfigDict(
        str_strip_whitespace=True,
        validate_assignment=True
    )

    java_files: List[str] = Field(
        ...,
        description="List of Java source file paths to compile (e.g., ['src/Main.java', 'src/Utils.java'])",
        min_length=1
    )
    java_home: str = Field(
        ...,
        description="Path to JAVA_HOME directory containing bin/javac (e.g., 'C:/Program Files/Java/jdk-17')"
    )
    home: Optional[str] = Field(
        default=None,
        description="Path to dependency home directory containing jar and class files"
    )
    classpath: Optional[str] = Field(
        default=None,
        description="Additional classpath entries for dependencies"
    )
    source_version: Optional[str] = Field(
        default=None,
        description="Java source version (e.g., '8', '11', '17')"
    )
    target_version: Optional[str] = Field(
        default=None,
        description="Java target version (e.g., '8', '11', '17')"
    )
    output_dir: Optional[str] = Field(
        default=None,
        description="Directory for compiled .class files (defaults to temp directory)"
    )
    verbose: bool = Field(
        default=False,
        description="Enable verbose compiler output"
    )

    @field_validator('java_files')
    @classmethod
    def validate_java_files(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("At least one Java file must be provided")
        for f in v:
            if not f.strip():
                raise ValueError("Java file paths cannot be empty")
        return v

    @field_validator('java_home')
    @classmethod
    def validate_java_home(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("JAVA_HOME cannot be empty")
        return v.strip()


def _find_javac(java_home: str) -> str:
    """Find javac executable in JAVA_HOME."""
    java_home_path = Path(java_home)
    javac_path = java_home_path / "bin" / "javac"

    if not javac_path.exists():
        javac_path = java_home_path / "bin" / "javac.exe"

    if not javac_path.exists():
        raise FileNotFoundError(
            f"javac not found in {java_home}/bin. "
            f"Please ensure JAVA_HOME points to a valid JDK installation."
        )

    return str(javac_path)


def _scan_home_directory(home_path: Path) -> List[str]:
    """
    Recursively scan home directory for classes directories and jar files.
    Returns a list of path entries for classpath.
    """
    cache_key = str(home_path)
    if cache_key in _classpath_cache:
        return _classpath_cache[cache_key]

    paths = []

    # Find all classes directories
    for classes_dir in home_path.rglob("classes"):
        if classes_dir.is_dir():
            paths.append(str(classes_dir))

    # Find all jar files
    for jar_file in home_path.rglob("*.jar"):
        if jar_file.is_file():
            paths.append(str(jar_file))

    _classpath_cache[cache_key] = paths
    return paths


def _write_classpath_file(paths: List[str], encoding: str = "utf-8") -> str:
    """Write classpath to a temp file and return its path.

    javac @file expects each line to be a separate argument.
    Format: first line is -cp, second line is the classpath value.
    """
    sep = os.path.pathsep
    content = "-cp\n" + sep.join(paths)

    # Write without BOM
    fd, filepath = tempfile.mkstemp(suffix=".txt", prefix="classpath_")
    try:
        os.write(fd, content.encode(encoding))
    finally:
        os.close(fd)

    return filepath


def _format_compiler_error(error_output: str, file_path: str) -> str:
    """Format compiler error output for readability."""
    if not error_output:
        return "Compilation failed with no error output"

    lines = error_output.strip().split("\n")
    formatted_lines = ["# Compilation Errors", ""]

    for line in lines:
        if line.strip():
            formatted_lines.append(f"```\n{line}\n```")

    return "\n".join(formatted_lines)


def _format_success_output(
    compiled_files: List[str],
    output_dir: str,
    compilation_time: float
) -> str:
    """Format successful compilation output."""
    lines = [
        "# Compilation Successful",
        "",
        f"**Output Directory**: `{output_dir}`",
        f"**Files Compiled**: {len(compiled_files)}",
        f"**Time**: {compilation_time:.3f}s",
        "",
        "## Compiled Files",
    ]

    for f in sorted(compiled_files):
        lines.append(f"- `{f}`")

    return "\n".join(lines)


def _get_java_libs(java_home: str) -> List[str]:
    """Get Java lib jars from JAVA_HOME."""
    lib_dir = Path(java_home) / "lib"
    paths = []

    if lib_dir.exists():
        for jar in lib_dir.glob("*.jar"):
            if jar.is_file():
                paths.append(str(jar))

    return paths


@mcp.tool(
    name="java_compile",
    annotations={
        "title": "Compile Java Files",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False
    }
)
async def java_compile(params: CompileInput) -> str:
    """
    Compile one or more Java source files using javac.

    This tool invokes the Java compiler (javac) from a specified JAVA_HOME
    to compile Java source files into bytecode. It supports custom classpaths,
    source/target versions, and output directories.

    When 'home' is specified, it recursively scans the entire directory
    for classes directories and jar files - suitable for large home directories
    with 100k+ classes.

    Args:
        params (CompileInput): Validated input parameters containing:
            - java_files (List[str]): List of Java source file paths to compile
            - java_home (str): Path to JAVA_HOME directory containing bin/javac
            - home (Optional[str]): Path to dependency home directory
            - classpath (Optional[str]): Additional classpath entries
            - source_version (Optional[str]): Java source version
            - target_version (Optional[str]): Java target version
            - output_dir (Optional[str]): Directory for .class files
            - verbose (bool): Enable verbose output

    Returns:
        str: Human-readable compilation result containing:
            - On success: list of compiled files, output directory, compilation time
            - On failure: formatted compiler error messages
    """
    classpath_file = None
    try:
        # Find javac
        javac_path = _find_javac(params.java_home)

        # Build output directory
        if params.output_dir:
            output_dir = params.output_dir
            os.makedirs(output_dir, exist_ok=True)
        else:
            output_dir = tempfile.mkdtemp(prefix="java_compile_")

        # Build classpath
        all_paths = []

        # Add home directory paths (recursively scanned)
        if params.home:
            home_path = Path(params.home)
            if home_path.exists():
                all_paths.extend(_scan_home_directory(home_path))

        # Add additional classpath
        if params.classpath:
            all_paths.append(params.classpath)

        # Add JAVA_HOME/lib
        all_paths.extend(_get_java_libs(params.java_home))

        # Write classpath to file (bypasses Windows command line length limit)
        if all_paths:
            classpath_file = _write_classpath_file(all_paths)

        # Build command
        cmd = [javac_path, "-encoding", "UTF-8"]

        if params.source_version:
            cmd.extend(["-source", params.source_version])
        if params.target_version:
            cmd.extend(["-target", params.target_version])

        cmd.extend(["-d", output_dir])

        if classpath_file:
            cmd.extend([f"@{classpath_file}"])

        if params.verbose:
            cmd.append("-verbose")

        cmd.extend(params.java_files)

        # Run compilation
        import time
        start_time = time.time()

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=300
        )

        compilation_time = time.time() - start_time

        if result.returncode != 0:
            return _format_compiler_error(result.stderr or result.stdout, ", ".join(params.java_files))

        # Find compiled files
        compiled = []
        output_path = Path(output_dir)
        for class_file in output_path.rglob("*.class"):
            compiled.append(str(class_file))

        return _format_success_output(compiled, output_dir, compilation_time)

    except FileNotFoundError as e:
        return f"Error: {e}"
    except subprocess.TimeoutExpired:
        return "Error: Compilation timed out after 300 seconds"
    except Exception as e:
        return f"Error: Compilation failed - {type(e).__name__}: {e}"
    finally:
        # Cleanup classpath file
        if classpath_file and os.path.exists(classpath_file):
            try:
                os.remove(classpath_file)
            except:
                pass


class RunInput(BaseModel):
    """Input model for Java execution."""
    model_config = ConfigDict(
        str_strip_whitespace=True,
        validate_assignment=True
    )

    class_name: str = Field(
        ...,
        description="Fully qualified Java class name to run (e.g., 'com.example.Main')",
        min_length=1
    )
    java_home: str = Field(
        ...,
        description="Path to JAVA_HOME directory containing bin/java"
    )
    home: Optional[str] = Field(
        default=None,
        description="Path to dependency home directory"
    )
    classpath: Optional[str] = Field(
        default=None,
        description="Additional classpath entries"
    )
    args: Optional[List[str]] = Field(
        default_factory=list,
        description="Command line arguments to pass to the Java program"
    )

    @field_validator('java_home')
    @classmethod
    def validate_java_home(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("JAVA_HOME cannot be empty")
        return v.strip()


@mcp.tool(
    name="java_run",
    annotations={
        "title": "Run Java Program",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False
    }
)
async def java_run(params: RunInput) -> str:
    """
    Run a compiled Java class using java command.

    This tool executes a Java program from a specified JAVA_HOME.
    When 'home' is specified, it recursively scans for dependencies.

    Args:
        params (RunInput): Validated input parameters containing:
            - class_name (str): Fully qualified class name
            - java_home (str): Path to JAVA_HOME directory
            - home (Optional[str]): Path to dependency home directory
            - classpath (Optional[str]): Additional classpath entries
            - args (Optional[List[str]]): Arguments to pass to the program

    Returns:
        str: Program output (stdout/stderr) or error message
    """
    classpath_file = None
    try:
        java_home_path = Path(params.java_home)
        java_path = java_home_path / "bin" / "java"

        if not java_path.exists():
            java_path = java_home_path / "bin" / "java.exe"

        if not java_path.exists():
            return f"Error: java not found in {params.java_home}/bin"

        # Build classpath
        all_paths = []

        if params.home:
            home_path = Path(params.home)
            if home_path.exists():
                all_paths.extend(_scan_home_directory(home_path))

        if params.classpath:
            all_paths.append(params.classpath)

        all_paths.extend(_get_java_libs(params.java_home))

        if all_paths:
            classpath_file = _write_classpath_file(all_paths)

        cmd = [str(java_path)]

        if classpath_file:
            cmd.extend([f"-cp @{classpath_file}"])

        cmd.append(params.class_name)

        if params.args:
            cmd.extend(params.args)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60
        )

        output = []
        if result.stdout:
            output.append(f"STDOUT:\n{result.stdout}")
        if result.stderr:
            output.append(f"STDERR:\n{result.stderr}")
        if result.returncode != 0:
            output.append(f"Exit code: {result.returncode}")

        return "\n\n".join(output) if output else "Program completed with no output"

    except subprocess.TimeoutExpired:
        return "Error: Program execution timed out after 60 seconds"
    except Exception as e:
        return f"Error: {type(e).__name__}: {e}"
    finally:
        if classpath_file and os.path.exists(classpath_file):
            try:
                os.remove(classpath_file)
            except:
                pass


@mcp.tool(
    name="java_scan_home",
    annotations={
        "title": "Scan Home Directory",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False
    }
)
async def java_scan_home(home: str) -> str:
    """
    Scan a home directory and return statistics about its contents.
    Useful for understanding what classes and jars are available.

    Args:
        home (str): Path to the home directory to scan

    Returns:
        str: Statistics about the home directory including:
            - Number of classes directories found
            - Number of jar files found
            - Total entries in classpath
            - Whether cache was used
    """
    try:
        home_path = Path(home)
        if not home_path.exists():
            return f"Error: Home directory does not exist: {home}"

        # Clear cache for this home to get fresh stats
        if home in _classpath_cache:
            del _classpath_cache[home]

        paths = _scan_home_directory(home_path)

        classes_dirs = [p for p in paths if p.endswith("classes")]
        jar_files = [p for p in paths if p.endswith(".jar")]

        lines = [
            "# Home Directory Scan Results",
            "",
            f"**Path**: `{home}`",
            f"**Classes Directories**: {len(classes_dirs)}",
            f"**Jar Files**: {len(jar_files)}",
            f"**Total Classpath Entries**: {len(paths)}",
            f"**Cached**: {'Yes' if home in _classpath_cache else 'No'}",
            "",
            "## Sample Classes Directories (first 10)",
        ]

        for d in sorted(classes_dirs)[:10]:
            lines.append(f"- `{d}`")

        if jar_files:
            lines.append("")
            lines.append("## Sample Jar Files (first 10)")
            for j in sorted(jar_files)[:10]:
                lines.append(f"- `{j}`")

        return "\n".join(lines)

    except Exception as e:
        return f"Error: {type(e).__name__}: {e}"


@mcp.tool(
    name="java_clear_cache",
    annotations={
        "title": "Clear Classpath Cache",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False
    }
)
async def java_clear_cache() -> str:
    """
    Clear the internal classpath cache.
    Use this when the home directory has been updated.

    Returns:
        str: Confirmation message
    """
    global _classpath_cache
    count = len(_classpath_cache)
    _classpath_cache = {}
    return f"Cache cleared. {count} entries removed."


if __name__ == "__main__":
    mcp.run()
