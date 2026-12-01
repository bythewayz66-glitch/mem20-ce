# frozen_string_literal: true

# Ruby client for mem20-ce (Apache-2.0).
#
# Talks to the Core Edition through the `mem20-ce` CLI, which must be on
# PATH (`pip install mem20-ce`). Every method below runs a real CLI call and
# returns its parsed result — nothing here is a stub.
#
#   client = Mem20CE::Client.new
#   id = client.remember("the deploy key rotates Monday", tags: ["ops"])
#   client.recall("deploy key")
#   client.contamination

require "json"
require "open3"

module Mem20CE
  VERSION = "0.2.0"

  class Error < StandardError; end

  class Client
    def initialize(store_path: File.expand_path("~/.mem20-ce/store"), cli: "mem20-ce")
      @store_path = store_path
      @cli = cli
    end

    # Store a grounded fact. Returns the record id.
    # status must be one of the core epistemic vocabulary; default "observed".
    def remember(content, tags: [], status: "observed")
      args = ["remember", content, "--status", status]
      tags.each { |t| args += ["--tag", t] }
      run(args).strip
    end

    # Store a simulated hypothesis. Never reaches grounded indexes.
    def remember_simulated(content, status: "hypothesis")
      run(["simulate", content, "--status", status]).strip
    end

    # Promote a simulated record to grounded. Requires recognised evidence:
    # a confirmation string, or a prediction ref + observed outcome pair.
    # Returns the new grounded record id.
    def promote(record_id, confirmation: nil, prediction_ref: nil, observed_outcome: nil)
      args = ["promote", record_id]
      args += ["--confirmation", confirmation] if confirmation
      args += ["--prediction-ref", prediction_ref] if prediction_ref
      args += ["--observed-outcome", observed_outcome] if observed_outcome
      run(args).strip
    end

    # Recall from the grounded partition only. Returns the parsed JSON:
    # {"hits" => [...], "healthy" => bool, "diagnostic" => {...}}.
    def recall(query, k: 5)
      JSON.parse(run(["recall", query, "-k", k.to_s]))
    end

    # Contamination audit. Returns the parsed JSON report.
    def contamination
      JSON.parse(run(["contamination"]))
    end

    # Combined health + contamination + drift. Returns the parsed JSON.
    def health
      JSON.parse(run(["health"]))
    end

    private

    def run(args)
      argv = [@cli, "--store", @store_path, *args]
      stdout, stderr, status = Open3.capture3(*argv)
      raise Error, "mem20-ce #{args.first} failed: #{stderr.strip}" unless status.success?

      stdout
    rescue Errno::ENOENT
      raise Error, "mem20-ce CLI not found on PATH; install it with `pip install mem20-ce`"
    end
  end
end
