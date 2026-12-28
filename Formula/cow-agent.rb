class CowAgent < Formula
  desc "Run parallel commands in copy-on-write workspaces and verify Git patches"
  homepage "https://github.com/harsha-iiiv/cow-agent"
  head "https://github.com/harsha-iiiv/cow-agent.git", branch: "main"

  depends_on "python@3.12"

  def install
    libexec.install "cow_agent", "cow-agent"
    unless build.head?
      metadata = libexec/"cow_agent_cli-#{version}.dist-info/METADATA"
      metadata.dirname.mkpath
      metadata.write <<~METADATA
        Metadata-Version: 2.1
        Name: cow-agent-cli
        Version: #{version}
      METADATA
    end
    python = Formula["python@3.12"].opt_bin/"python3.12"
    (bin/"cow-agent").write_env_script python, %("#{libexec}/cow-agent"), {}
  end

  test do
    assert_match "AGENT_INDEX", shell_output("#{bin}/cow-agent --help")
    assert_match version.to_s, shell_output("#{bin}/cow-agent --version") unless build.head?
  end
end
